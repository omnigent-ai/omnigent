"""Copying the owner's cookies for chosen sites from their everyday Google Chrome.

"Copy from my Chrome" reads the cookies of the listed sites from the Google
Chrome profile the host's user used last and adds them to the host's running
Chrome over the DevTools protocol:

1. Find the everyday Chrome folder (:func:`everyday_chrome_dir`) and its
   last-used profile (:func:`find_cookie_source`). Both must belong to the
   host's user. The everyday profile is only ever read, through a private copy.
2. Copy its cookie database, with any ``-wal`` or ``-journal`` file, into a
   private folder (:func:`snapshot_cookie_files`), again if Chrome wrote to it
   meanwhile, and read the listed sites' rows (:func:`read_cookie_rows`): each
   site, its subdomains, and the domain cookies of its parent domains.
3. Read Chrome's "Chrome Safe Storage" password from the macOS login Keychain
   in this process (:func:`read_safe_storage_password`, Security.framework's
   ``SecItemCopyMatching``). macOS asks the user at the Mac's screen, naming
   the program running the host, on each copy unless they chose Always Allow.
   Derive Chrome's ``v10`` key and decrypt the values (:func:`decrypt_cookie_value`).
4. Add them with ``Storage.setCookies`` on the browser target, and read them
   back with ``Storage.getCookies`` to count what Chrome kept (:class:`SignInCopier`).

The host's Chrome keeps running throughout. It can't read the everyday Chrome's
stored values itself: on macOS, Chrome gives a profile in a non-default
``--user-data-dir`` its own key. So the values are decrypted here. The key
(which also protects Chrome's saved passwords) and the plaintext values stay in
this process's memory; nothing here writes them to a file or logs a cookie, a
value or a site above debug level.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import dataclasses
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from omnigent.host.chrome_browser_host import ChromeBrowserMode
from omnigent.host.frames import MAX_REPORTED_COPY_SITES
from omnigent.runner.chrome_browser import (
    CdpCommandError,
    connect_cdp,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_profile import normalize_sign_in_domains

if TYPE_CHECKING:
    from omnigent.host.chrome_browser_host import ChromeBrowserHost
    from omnigent.runner.chrome_browser import CdpConnection

_logger = logging.getLogger(__name__)

_MAC_EVERYDAY_CHROME: Final[tuple[str, ...]] = (
    "Library",
    "Application Support",
    "Google",
    "Chrome",
)
_LOCAL_STATE: Final[str] = "Local State"
_DEFAULT_PROFILE: Final[str] = "Default"
# A windowed Chrome keeps cookies under Network/ (since Chrome 96); older ones beside the profile.
_COOKIE_FILES: Final[tuple[tuple[str, ...], ...]] = (("Network", "Cookies"), ("Cookies",))
_SIDE_FILE_SUFFIXES: Final[tuple[str, ...]] = ("-wal", "-journal")
_SNAPSHOT_ATTEMPTS: Final[int] = 5
_SNAPSHOT_RETRY_S: Final[float] = 0.2

# The Keychain item Google Chrome keeps its cookie password in.
SAFE_STORAGE_SERVICE: Final[str] = "Chrome Safe Storage"
SAFE_STORAGE_ACCOUNT: Final[str] = "Chrome"
_SECURITY_FRAMEWORK: Final[str] = "/System/Library/Frameworks/Security.framework/Security"
_CORE_FOUNDATION: Final[str] = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_CF_STRING_ENCODING_UTF8: Final[int] = 0x08000100
# SecItemCopyMatching results (OSStatus).
_ERR_SEC_SUCCESS: Final[int] = 0
_ERR_SEC_ITEM_NOT_FOUND: Final[int] = -25300
_ERR_SEC_INTERACTION_NOT_ALLOWED: Final[int] = -25308
# macOS shows its prompt on the Mac's screen; the user may take a while.
KEYCHAIN_TIMEOUT_S: Final[float] = 90.0
# After a prompt is denied or goes unanswered, so prompts can't be raised over and over.
KEYCHAIN_COOLDOWN_S: Final[float] = 60.0

# Chrome's PBKDF2 parameters for the macOS "v10" AES key.
_KEY_SALT: Final[bytes] = b"saltysalt"
_KEY_ITERATIONS: Final[int] = 1003
_KEY_LENGTH: Final[int] = 16
_IV: Final[bytes] = b" " * 16
_V10: Final[bytes] = b"v10"
# Chrome 130+ prepends SHA-256(host_key) to the plaintext (domain binding).
_DOMAIN_HASH_LENGTH: Final[int] = 32
# Chrome's cookie times count microseconds from 1601-01-01.
_CHROME_EPOCH_OFFSET_S: Final[int] = 11_644_473_600
_SAME_SITE: Final[Mapping[int, str]] = {0: "None", 1: "Lax", 2: "Strict"}
_PRIORITY: Final[Mapping[int, str]] = {0: "Low", 1: "Medium", 2: "High"}
_SOURCE_SCHEME: Final[Mapping[int, str]] = {0: "Unset", 1: "NonSecure", 2: "Secure"}

# Why a copy is refused: code -> what the tab shows.
REFUSED_UNSUPPORTED_PLATFORM: Final[str] = "unsupported_platform"
REFUSED_NO_SOURCE: Final[str] = "no_source"
REFUSED_SOURCE_NOT_OWNED: Final[str] = "source_not_owned"
REFUSED_SOURCE_BUSY: Final[str] = "source_busy"
REFUSED_SOURCE_UNREADABLE: Final[str] = "source_unreadable"
REFUSED_KEYCHAIN_DENIED: Final[str] = "keychain_denied"
REFUSED_KEYCHAIN_TIMEOUT: Final[str] = "keychain_timeout"
REFUSED_KEYCHAIN_MISSING: Final[str] = "keychain_missing"
REFUSED_KEYCHAIN_NO_SCREEN: Final[str] = "keychain_no_screen"
REFUSED_KEYCHAIN_WAITING: Final[str] = "keychain_waiting"
REFUSED_KEYCHAIN_COOLDOWN: Final[str] = "keychain_cooldown"
REFUSAL_MESSAGES: Final[Mapping[str, str]] = {
    REFUSED_UNSUPPORTED_PLATFORM: (
        "Copying from your Chrome works only on macOS hosts for now; Linux and Windows "
        "aren't supported yet."
    ),
    REFUSED_NO_SOURCE: (
        "There's no Chrome to copy from on this host: Google Chrome hasn't been used here "
        "by this host's user."
    ),
    REFUSED_SOURCE_NOT_OWNED: (
        "Your Chrome's profile on this host belongs to another user, so it isn't copied."
    ),
    REFUSED_SOURCE_BUSY: (
        "Your Chrome kept changing its cookies while they were copied. Try again."
    ),
    REFUSED_SOURCE_UNREADABLE: "The host couldn't read your Chrome's cookies.",
    REFUSED_KEYCHAIN_DENIED: (
        "macOS didn't let the host read Chrome's cookie key from the Keychain. Try again "
        "and choose Allow, or unlock the login Keychain."
    ),
    REFUSED_KEYCHAIN_TIMEOUT: (
        "macOS's Keychain prompt on the host wasn't answered in time. Try again when "
        "someone is at the Mac."
    ),
    REFUSED_KEYCHAIN_MISSING: (
        "Chrome's cookie key isn't in this host's login Keychain. Open Google Chrome on "
        "the host once, then try again."
    ),
    REFUSED_KEYCHAIN_NO_SCREEN: (
        "No one is signed in at this Mac's screen, so macOS can't ask to share Chrome's "
        "cookie key. Sign in at the Mac, then try again."
    ),
    REFUSED_KEYCHAIN_WAITING: (
        "macOS is still waiting for an answer to the last Keychain prompt on the host. "
        "Answer it, then try again."
    ),
    REFUSED_KEYCHAIN_COOLDOWN: (
        "The last Keychain prompt was turned down or went unanswered. Try again in a minute."
    ),
}

# Results of SignInCopier.copy() and preview().
COPY_OK: Final[str] = "ok"
COPY_REFUSED: Final[str] = "refused"
COPY_BUSY: Final[str] = "busy"
COPY_INVALID: Final[str] = "invalid"
COPY_UNAVAILABLE: Final[str] = "unavailable"
COPY_FAILED: Final[str] = "failed"


class SignInCopyRefused(Exception):
    """The copy can't run; :attr:`code` is a key of :data:`REFUSAL_MESSAGES`."""

    def __init__(self, code: str) -> None:
        super().__init__(REFUSAL_MESSAGES[code])
        self.code = code

    @property
    def message(self) -> str:
        return REFUSAL_MESSAGES[self.code]


class CookieDecryptError(Exception):
    """A cookie value isn't ``v10`` or doesn't decrypt with Chrome's key."""


@dataclasses.dataclass(frozen=True)
class CookieSource:
    """The everyday Chrome profile cookies are copied from."""

    root: Path
    profile: str
    """The profile's folder name, e.g. ``"Default"`` or ``"Profile 1"``."""
    display_name: str
    """The name Chrome shows for it, e.g. ``"Work"``; the folder name if it has none."""
    cookies: Path


@dataclasses.dataclass(frozen=True)
class CookieRow:
    """One cookie as Chrome stores it; ``encrypted`` is still encrypted."""

    host_key: str
    name: str
    path: str
    value: str
    encrypted: bytes
    expires_utc: int
    secure: bool
    http_only: bool
    same_site: int
    priority: int = 1
    source_scheme: int = 0
    source_port: int = -1

    def __repr__(self) -> str:
        # Never show the value, even encrypted, in a log or a test failure.
        return f"CookieRow(host_key={self.host_key!r}, name={self.name!r}, path={self.path!r})"


@dataclasses.dataclass(frozen=True)
class SignInCopyResult:
    """What a copy did, or for a preview, what it would use.

    :param status: One of the ``COPY_*`` results.
    :param reason: For ``refused``, a code from :data:`REFUSAL_MESSAGES`.
    :param copied: Cookies Chrome holds after the copy, read back from it.
    :param domains: The sites copied, or for a preview, the setting's sites.
    :param domains_copied: Listed sites with at least one cookie Chrome now holds.
    :param domains_without_cookies: Listed sites the everyday Chrome had no cookies for.
    :param domains_rejected: Listed sites with a cookie Chrome didn't keep.
    :param skipped: Cookies that couldn't be decrypted (not ``v10``, or a bad value).
    :param source_profile: The everyday Chrome profile's name, as Chrome shows it.
    :param sites_total: For a copy of every site, how many sites it had; the site lists
        then name at most :data:`MAX_REPORTED_COPY_SITES` of them.
    :param sites_copied_total: For a copy of every site, how many have a cookie Chrome holds.
    """

    status: str
    error: str | None = None
    reason: str | None = None
    copied: int = 0
    domains: tuple[str, ...] = ()
    domains_copied: tuple[str, ...] = ()
    domains_without_cookies: tuple[str, ...] = ()
    domains_rejected: tuple[str, ...] = ()
    skipped: int = 0
    source_profile: str | None = None
    sites_total: int | None = None
    sites_copied_total: int | None = None

    @classmethod
    def refused(cls, refusal: SignInCopyRefused) -> SignInCopyResult:
        return cls(COPY_REFUSED, error=refusal.message, reason=refusal.code)


def everyday_chrome_dir(system: str | None = None, home: Path | None = None) -> Path:
    """The host user's everyday Google Chrome folder.

    :raises SignInCopyRefused: On a platform other than macOS.
    """
    system = sys.platform if system is None else system
    if system != "darwin":
        raise SignInCopyRefused(REFUSED_UNSUPPORTED_PLATFORM)
    return (Path.home() if home is None else home).joinpath(*_MAC_EVERYDAY_CHROME)


def valid_profile_name(name: object) -> bool:
    """Whether *name* is one path component naming a profile folder, like ``Profile 1``."""
    return (
        isinstance(name, str)
        and bool(name)
        and name not in {".", ".."}
        and not any(char in name for char in ("/", "\\", "\0"))
        and Path(name).name == name
    )


def _owned_by_user(path: Path) -> bool:
    getuid = getattr(os, "getuid", None)
    return getuid is None or path.stat().st_uid == getuid()


def _local_state(root: Path) -> dict[str, Any]:
    try:
        local_state = json.loads((root / _LOCAL_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    profile = local_state.get("profile") if isinstance(local_state, dict) else None
    return profile if isinstance(profile, dict) else {}


def find_cookies_file(profile_dir: Path) -> Path | None:
    """The cookie database of a windowed Chrome's profile folder, if it has one."""
    for parts in _COOKIE_FILES:
        candidate = profile_dir.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def find_cookie_source(root: Path) -> CookieSource:
    """The last-used profile in the everyday Chrome folder *root*, and its cookie file.

    Reads ``profile.last_used`` from ``Local State``, falling back to ``Default``.
    The ownership checks keep out another user's folder, not one this user made.

    :raises SignInCopyRefused: If there is no such profile or cookie file, or it
        isn't the host user's.
    """
    if not root.is_dir():
        raise SignInCopyRefused(REFUSED_NO_SOURCE)
    if not _owned_by_user(root):
        raise SignInCopyRefused(REFUSED_SOURCE_NOT_OWNED)
    profile_section = _local_state(root)
    last_used = profile_section.get("last_used") or _DEFAULT_PROFILE
    if not valid_profile_name(last_used):
        raise SignInCopyRefused(REFUSED_SOURCE_UNREADABLE)
    profile_dir = root / last_used
    cookies = find_cookies_file(profile_dir)
    if cookies is None:
        raise SignInCopyRefused(REFUSED_NO_SOURCE)
    if cookies.is_symlink() or not _owned_by_user(profile_dir) or not _owned_by_user(cookies):
        raise SignInCopyRefused(REFUSED_SOURCE_NOT_OWNED)
    info = profile_section.get("info_cache")
    entry = info.get(last_used) if isinstance(info, dict) else None
    shown = entry.get("name") if isinstance(entry, dict) else None
    display_name = shown.strip() if isinstance(shown, str) and shown.strip() else last_used
    return CookieSource(root, last_used, display_name, cookies)


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


def snapshot_cookie_files(
    cookies: Path,
    destination: Path,
    *,
    attempts: int = _SNAPSHOT_ATTEMPTS,
    retry_s: float = _SNAPSHOT_RETRY_S,
    copy: Callable[[Path, Path], object] = shutil.copyfile,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Copy *cookies* and its ``-wal``/``-journal`` files into the folder *destination*.

    A running Chrome may write while the files are copied, so each copy is kept
    only if no file's size or modification time changed during it.

    :returns: The copied database.
    :raises SignInCopyRefused: If the files kept changing, or couldn't be read.
    """
    sources = [
        cookies,
        *(cookies.with_name(cookies.name + suffix) for suffix in _SIDE_FILE_SUFFIXES),
    ]
    target = destination / cookies.name
    for attempt in range(attempts):
        if attempt:
            sleep(retry_s)
        before = [_signature(path) for path in sources]
        if before[0] is None:
            raise SignInCopyRefused(REFUSED_NO_SOURCE)
        try:
            for path, signature in zip(sources, before, strict=True):
                copied = destination / path.name
                copied.unlink(missing_ok=True)
                if signature is not None:
                    copy(path, copied)
        except FileNotFoundError:
            # A journal that went away mid-copy: the files changed.
            continue
        except OSError as exc:
            raise SignInCopyRefused(REFUSED_SOURCE_UNREADABLE) from exc
        if [_signature(path) for path in sources] == before:
            return target
    raise SignInCopyRefused(REFUSED_SOURCE_BUSY)


def _is_ip_address(domain: str) -> bool:
    return all(label.isdigit() for label in domain.split("."))


def parent_domain_keys(domain: str) -> list[str]:
    """The domain-cookie keys of *domain*'s parents: ``.example.com`` for ``app.example.com``.

    A top-level domain never holds cookies, and an IP address has no parent.
    """
    if _is_ip_address(domain):
        return []
    labels = domain.split(".")
    return ["." + ".".join(labels[index:]) for index in range(1, len(labels) - 1)]


def cookie_in_site(host_key: str, domain: str) -> bool:
    """Whether a cookie with *host_key* applies within the site *domain*.

    That is the site itself, any subdomain (``evilexample.com`` isn't one of
    ``example.com``), and a domain cookie set on one of its parent domains.
    """
    if _is_ip_address(domain):
        return host_key == domain
    bare = host_key.removeprefix(".")
    if bare == domain or bare.endswith("." + domain):
        return True
    return host_key in parent_domain_keys(domain)


def domain_filter(domains: Sequence[str]) -> tuple[str, list[str | int]]:
    """SQL matching ``host_key`` as :func:`cookie_in_site` does, and its parameters."""
    clauses: list[str] = []
    params: list[str | int] = []
    for domain in domains:
        if _is_ip_address(domain):
            clauses.append("host_key = ?")
            params.append(domain)
            continue
        suffix = "." + domain
        clauses.append("(host_key = ? OR host_key = ? OR substr(host_key, ?) = ?)")
        params.extend([domain, suffix, -len(suffix), suffix])
        parents = parent_domain_keys(domain)
        if parents:
            clauses.append(f"host_key IN ({', '.join('?' for _ in parents)})")
            params.extend(parents)
    return " OR ".join(clauses) or "0", params


def _now_chrome_time() -> int:
    return (int(time.time()) + _CHROME_EPOCH_OFFSET_S) * 1_000_000


def read_cookie_rows(copied: Path, domains: Sequence[str] | None) -> list[CookieRow]:
    """Read the unexpired cookies of *domains* (every site's when None) from *copied*, a
    private copy of the database.

    Session cookies are kept: they work until the host's Chrome next restarts.
    Partitioned cookies are left out, since set without their partition they
    would apply more widely than the site meant. The copy is opened
    ``query_only``; SQLite may still finish a write Chrome left half done, but
    only in the copy.

    :raises SignInCopyRefused: If it isn't a cookie database this can read.
    """
    try:
        connection = sqlite3.connect(copied)
    except sqlite3.Error as exc:
        raise SignInCopyRefused(REFUSED_SOURCE_UNREADABLE) from exc
    try:
        connection.execute("PRAGMA query_only = ON")
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(cookies)")}
        where, params = ("1", []) if domains is None else domain_filter(domains)
        where = f"({where}) AND (expires_utc = 0 OR expires_utc > ?)"
        params = [*params, _now_chrome_time()]
        if "top_frame_site_key" in columns:
            where += " AND top_frame_site_key = ''"
        # Older schemas lack these; their defaults are what Chrome assumes then.
        optional = ", ".join(
            column if column in columns else default
            for column, default in (
                ("priority", "1"),
                ("source_scheme", "0"),
                ("source_port", "-1"),
            )
        )
        rows = connection.execute(
            "SELECT host_key, name, path, value, encrypted_value, expires_utc, is_secure, "
            # Only fixed names and placeholders vary in the text; values are parameters.
            f"is_httponly, samesite, {optional} FROM cookies WHERE {where}",
            params,
        ).fetchall()
    except sqlite3.Error as exc:
        raise SignInCopyRefused(REFUSED_SOURCE_UNREADABLE) from exc
    finally:
        connection.close()
    return [
        CookieRow(
            host_key=str(host_key),
            name=str(name),
            path=str(path) if path else "/",
            value=value if isinstance(value, str) else "",
            encrypted=bytes(encrypted or b""),
            expires_utc=int(expires or 0),
            secure=bool(secure),
            http_only=bool(http_only),
            same_site=int(same_site if same_site is not None else -1),
            priority=int(priority),
            source_scheme=int(source_scheme),
            source_port=int(source_port),
        )
        for (
            host_key,
            name,
            path,
            value,
            encrypted,
            expires,
            secure,
            http_only,
            same_site,
            priority,
            source_scheme,
            source_port,
        ) in rows
    ]


def cookie_key(password: str) -> bytes:
    """Chrome's AES-128 key for ``v10`` values, from its Keychain password."""
    return hashlib.pbkdf2_hmac(
        "sha1", password.encode("utf-8"), _KEY_SALT, _KEY_ITERATIONS, _KEY_LENGTH
    )


def decrypt_cookie_value(row: CookieRow, key: bytes) -> str:
    """The plaintext value of *row*: AES-128-CBC with a 16-space IV, PKCS#7 padded.

    Chrome 130+ binds a value to its host by prefixing SHA-256(host_key), which
    is removed. A row stored unencrypted keeps its plain ``value``.

    :raises CookieDecryptError: If the value isn't ``v10`` or doesn't decrypt.
    """
    if not row.encrypted:
        return row.value
    body = row.encrypted[len(_V10) :]
    if not row.encrypted.startswith(_V10) or not body or len(body) % 16:
        raise CookieDecryptError("not a v10 value")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(_IV)).decryptor()
    padded = decryptor.update(body) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        plaintext = unpadder.update(padded) + unpadder.finalize()
    except ValueError as exc:
        raise CookieDecryptError("bad padding") from exc
    if plaintext[:_DOMAIN_HASH_LENGTH] == hashlib.sha256(row.host_key.encode("utf-8")).digest():
        plaintext = plaintext[_DOMAIN_HASH_LENGTH:]
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CookieDecryptError("not text") from exc


def devtools_cookie(row: CookieRow, value: str) -> dict[str, Any]:
    """*row* as a DevTools ``Network.CookieParam``; a session cookie gets no ``expires``.

    A host-only cookie is set by ``url``, so it stays host-only; a domain cookie
    by its dotted ``domain``.
    """
    path = row.path if row.path.startswith("/") else "/"
    cookie: dict[str, Any] = {
        "name": row.name,
        "value": value,
        "path": path,
        "secure": row.secure,
        "httpOnly": row.http_only,
    }
    if row.host_key.startswith("."):
        cookie["domain"] = row.host_key
    else:
        cookie["url"] = f"{'https' if row.secure else 'http'}://{row.host_key}{path}"
    if (same_site := _SAME_SITE.get(row.same_site)) is not None:
        cookie["sameSite"] = same_site
    if (priority := _PRIORITY.get(row.priority)) is not None:
        cookie["priority"] = priority
    if (source_scheme := _SOURCE_SCHEME.get(row.source_scheme)) is not None:
        cookie["sourceScheme"] = source_scheme
    if row.source_port == -1 or 1 <= row.source_port <= 65535:
        cookie["sourcePort"] = row.source_port
    if row.expires_utc > 0:
        cookie["expires"] = row.expires_utc / 1_000_000 - _CHROME_EPOCH_OFFSET_S
    return cookie


def _reported_domain(cookie: Mapping[str, Any]) -> str:
    """The ``domain`` Chrome reports for a cookie set from *cookie*."""
    if "domain" in cookie:
        return str(cookie["domain"])
    return str(cookie["url"]).split("://", 1)[1].split("/", 1)[0]


def keychain_refusal(status: int) -> SignInCopyRefused | None:
    """Why a ``SecItemCopyMatching`` *status* means no password; None on success."""
    if status == _ERR_SEC_SUCCESS:
        return None
    if status == _ERR_SEC_ITEM_NOT_FOUND:
        return SignInCopyRefused(REFUSED_KEYCHAIN_MISSING)
    if status == _ERR_SEC_INTERACTION_NOT_ALLOWED:
        return SignInCopyRefused(REFUSED_KEYCHAIN_NO_SCREEN)
    # Only the status is logged, never anything about the item's contents.
    _logger.info("Keychain read for Chrome's cookie key ended with status %d", status)
    return SignInCopyRefused(REFUSED_KEYCHAIN_DENIED)


def read_keychain_password(service: str, account: str) -> str:
    """The generic password *service*/*account* from the login Keychain, read in this process.

    Calls Security.framework's ``SecItemCopyMatching`` through ``ctypes``, so a
    grant the user gives belongs to the program running the host, not to a
    shared tool like ``/usr/bin/security``. Blocks while macOS shows its prompt.

    :raises SignInCopyRefused: If the item is missing, the read is denied, or no
        one is at the Mac's screen to be asked.
    """
    try:
        security = ctypes.CDLL(_SECURITY_FRAMEWORK)
        core = ctypes.CDLL(_CORE_FOUNDATION)
    except OSError as exc:
        raise SignInCopyRefused(REFUSED_UNSUPPORTED_PLATFORM) from exc
    void_p = ctypes.c_void_p
    core.CFStringCreateWithCString.restype = void_p
    core.CFStringCreateWithCString.argtypes = [void_p, ctypes.c_char_p, ctypes.c_uint32]
    core.CFDictionaryCreate.restype = void_p
    core.CFDictionaryCreate.argtypes = [
        void_p,
        ctypes.POINTER(void_p),
        ctypes.POINTER(void_p),
        ctypes.c_long,
        void_p,
        void_p,
    ]
    core.CFDataGetLength.restype = ctypes.c_long
    core.CFDataGetLength.argtypes = [void_p]
    core.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_char)
    core.CFDataGetBytePtr.argtypes = [void_p]
    core.CFRelease.argtypes = [void_p]
    security.SecItemCopyMatching.restype = ctypes.c_int32
    security.SecItemCopyMatching.argtypes = [void_p, ctypes.POINTER(void_p)]

    def constant(library: ctypes.CDLL, name: str) -> int | None:
        return void_p.in_dll(library, name).value

    owned: list[int] = []

    def cf_string(text: str) -> int:
        reference = core.CFStringCreateWithCString(
            None, text.encode("utf-8"), _CF_STRING_ENCODING_UTF8
        )
        owned.append(reference)
        return reference

    try:
        pairs = [
            (constant(security, "kSecClass"), constant(security, "kSecClassGenericPassword")),
            (constant(security, "kSecAttrService"), cf_string(service)),
            (constant(security, "kSecAttrAccount"), cf_string(account)),
            (constant(security, "kSecReturnData"), constant(core, "kCFBooleanTrue")),
            (constant(security, "kSecMatchLimit"), constant(security, "kSecMatchLimitOne")),
        ]
        keys = (void_p * len(pairs))(*(key for key, _value in pairs))
        values = (void_p * len(pairs))(*(value for _key, value in pairs))
        query = core.CFDictionaryCreate(
            None,
            keys,
            values,
            len(pairs),
            ctypes.addressof(ctypes.c_char.in_dll(core, "kCFTypeDictionaryKeyCallBacks")),
            ctypes.addressof(ctypes.c_char.in_dll(core, "kCFTypeDictionaryValueCallBacks")),
        )
        owned.append(query)
        result = void_p()
        status = security.SecItemCopyMatching(query, ctypes.byref(result))
        if status == _ERR_SEC_SUCCESS and result.value:
            owned.append(result.value)
            data = ctypes.string_at(
                core.CFDataGetBytePtr(result.value), core.CFDataGetLength(result.value)
            )
        else:
            data = b""
    finally:
        for reference in owned:
            if reference:
                core.CFRelease(reference)
    if (refusal := keychain_refusal(status)) is not None:
        raise refusal
    try:
        password = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A lossy decode would give a wrong key, and every cookie would be skipped.
        raise SignInCopyRefused(REFUSED_KEYCHAIN_DENIED) from exc
    if not password:
        raise SignInCopyRefused(REFUSED_KEYCHAIN_MISSING)
    return password


# The Keychain read runs on a thread that can't be stopped once macOS shows its
# prompt; while it runs, no second read starts, so prompts never stack up.
_keychain_reading = threading.Lock()


async def read_safe_storage_password(
    timeout_s: float = KEYCHAIN_TIMEOUT_S,
    *,
    service: str = SAFE_STORAGE_SERVICE,
    account: str = SAFE_STORAGE_ACCOUNT,
) -> str:
    """Google Chrome's "Chrome Safe Storage" password from the login Keychain.

    Reads in this process (:func:`read_keychain_password`) on a thread. If the
    prompt isn't answered in *timeout_s*, or the copy is cancelled, the answer
    that comes later is dropped, and no new read starts until it does.

    :raises SignInCopyRefused: If it is denied, times out, or the item is missing.
    """
    if not _keychain_reading.acquire(blocking=False):
        raise SignInCopyRefused(REFUSED_KEYCHAIN_WAITING)

    def read() -> str:
        try:
            return read_keychain_password(service, account)
        finally:
            _keychain_reading.release()

    try:
        reading = asyncio.ensure_future(asyncio.to_thread(read))
    except BaseException:
        _keychain_reading.release()
        raise
    # A late answer, after a timeout or a cancel, is dropped without a warning.
    reading.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        return await asyncio.wait_for(asyncio.shield(reading), timeout=timeout_s)
    except TimeoutError as exc:
        raise SignInCopyRefused(REFUSED_KEYCHAIN_TIMEOUT) from exc


@dataclasses.dataclass(frozen=True)
class _Plan:
    """Decrypted cookies ready to add; held in memory for one copy only."""

    cookies: list[dict[str, Any]]
    sites: list[list[str]]
    """For each cookie, the listed sites it belongs to."""
    skipped: int


def plan_cookies(
    rows: Sequence[CookieRow], sites_of: Callable[[CookieRow], list[str]], key: bytes
) -> _Plan:
    """Decrypt *rows* into DevTools cookies, counting the ones that don't decrypt.

    :param sites_of: The sites a row counts for.
    """
    cookies: list[dict[str, Any]] = []
    sites: list[list[str]] = []
    skipped = 0
    for row in rows:
        try:
            value = decrypt_cookie_value(row, key)
        except CookieDecryptError:
            skipped += 1
            continue
        cookies.append(devtools_cookie(row, value))
        sites.append(sites_of(row))
    return _Plan(cookies, sites, skipped)


def _own_site(row: CookieRow) -> list[str]:
    """A cookie's own site, as a copy of every site counts it: linear, with no matching."""
    return [row.host_key.removeprefix(".")]


async def _connect_browser(cdp_url: str) -> CdpConnection:
    return await connect_cdp(await resolve_browser_websocket_url(cdp_url))


class SignInCopier:
    """Copies the owner's cookies for chosen sites into the host's running Chrome."""

    def __init__(
        self,
        chrome: ChromeBrowserHost,
        *,
        setting: Callable[[], Sequence[str]],
        busy: Callable[[], bool],
        source_dir: Callable[[], Path] = everyday_chrome_dir,
        read_password: Callable[[], Awaitable[str]] = read_safe_storage_password,
        connect: Callable[[str], Awaitable[CdpConnection]] = _connect_browser,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        :param chrome: The host's Chrome, which the cookies are added to.
        :param setting: Returns the sites the host's setting lists now.
        :param busy: Whether setup or a reset holds Chrome now; checked before the
            copy and again right before cookies are added.
        :param source_dir: Returns the everyday Chrome folder.
        :param read_password: Reads Chrome's Keychain password; tests inject a fixed one.
        :param connect: Opens a DevTools connection to the browser at a ``cdp_url``.
        :param clock: Monotonic clock for the cooldown after a turned-down prompt.
        """
        self._chrome = chrome
        self._setting = setting
        self._busy = busy
        self._source_dir = source_dir
        self._read_password = read_password
        self._connect = connect
        self._clock = clock
        self._copying = False
        self._keychain_retry_at = 0.0

    @property
    def copying(self) -> bool:
        """Whether a copy is under way, so setup and a reset wait for it."""
        return self._copying

    def _chrome_unavailable(self) -> SignInCopyResult | None:
        if self._busy():
            return SignInCopyResult(
                COPY_BUSY,
                error="Browser setup or a reset is running. Try again when it finishes.",
            )
        if self._chrome.mode is not ChromeBrowserMode.RUNNING or self._chrome.pid is None:
            return SignInCopyResult(COPY_UNAVAILABLE, error="The host's Chrome isn't running.")
        return None

    def _not_now(self) -> SignInCopyResult | None:
        """Why no copy may start now, checked before anything is read."""
        if self._copying:
            return SignInCopyResult(
                COPY_BUSY, error="Another copy is running. Try again when it finishes."
            )
        return self._chrome_unavailable()

    async def preview(self) -> SignInCopyResult:
        """The everyday profile and the setting's sites, or why a copy can't run.

        Reads only Chrome's ``Local State`` and checks its cookie file exists; it
        never asks the Keychain.
        """
        not_now = self._not_now()
        if not_now is not None and not_now.status != COPY_BUSY:
            return not_now
        try:
            source = await asyncio.to_thread(self._find_source)
        except SignInCopyRefused as refused:
            return SignInCopyResult.refused(refused)
        return SignInCopyResult(
            not_now.status if not_now is not None else COPY_OK,
            error=not_now.error if not_now is not None else None,
            domains=tuple(self._setting()),
            source_profile=source.display_name,
        )

    async def copy(
        self, session_id: str, domains: Sequence[str] | None = None, *, all_sites: bool = False
    ) -> SignInCopyResult:
        """Copy the cookies of *domains* (the setting's when None) into the host's Chrome.

        With *all_sites*, every site the everyday Chrome has, each cookie counted for its own.
        """
        not_now = self._not_now()
        if not_now is not None:
            return not_now
        if all_sites:
            self._copying = True
            try:
                return await self._run(session_id, None)
            finally:
                self._copying = False
        try:
            chosen = tuple(
                normalize_sign_in_domains(self._setting() if domains is None else domains)
            )
        except ValueError as exc:
            return SignInCopyResult(COPY_INVALID, error=f"Couldn't copy: {exc}.")
        if not chosen:
            return SignInCopyResult(COPY_INVALID, error="Add at least one site to copy.")
        # Set before any await: setup, a reset and a second copy wait until it ends.
        self._copying = True
        try:
            return await self._run(session_id, chosen)
        finally:
            self._copying = False

    def _find_source(self) -> CookieSource:
        return find_cookie_source(self._source_dir())

    async def _password(self) -> str:
        """Chrome's Keychain password, refusing again soon after a turned-down prompt."""
        if self._clock() < self._keychain_retry_at:
            raise SignInCopyRefused(REFUSED_KEYCHAIN_COOLDOWN)
        try:
            return await self._read_password()
        except SignInCopyRefused as refused:
            if refused.code in {REFUSED_KEYCHAIN_DENIED, REFUSED_KEYCHAIN_TIMEOUT}:
                self._keychain_retry_at = self._clock() + KEYCHAIN_COOLDOWN_S
            raise

    async def _run(self, session_id: str, wanted: tuple[str, ...] | None) -> SignInCopyResult:
        try:
            source, rows = await asyncio.to_thread(self._read_rows, wanted)
        except SignInCopyRefused as refused:
            return SignInCopyResult.refused(refused)
        every_site = wanted is None
        if every_site:
            # Each cookie counts for its own site, so nothing is matched and none is missing.
            domains = tuple(sorted({_own_site(row)[0] for row in rows}))
            without: tuple[str, ...] = ()

            def sites_of(row: CookieRow) -> list[str]:
                return _own_site(row)
        else:
            domains = wanted or ()
            without = tuple(
                domain
                for domain in domains
                if not any(cookie_in_site(row.host_key, domain) for row in rows)
            )

            def sites_of(row: CookieRow) -> list[str]:
                return [domain for domain in domains if cookie_in_site(row.host_key, domain)]

        result = SignInCopyResult(
            COPY_OK,
            domains=domains[:MAX_REPORTED_COPY_SITES] if every_site else domains,
            domains_without_cookies=without,
            source_profile=source.display_name,
            sites_total=len(domains) if every_site else None,
            sites_copied_total=0 if every_site else None,
        )
        if not rows:
            # Nothing to add, so the Keychain isn't asked either.
            return result
        try:
            plan = plan_cookies(rows, sites_of, cookie_key(await self._password()))
        except SignInCopyRefused as refused:
            return SignInCopyResult.refused(refused)
        result = dataclasses.replace(result, skipped=plan.skipped)
        if not plan.cookies:
            return result
        # The Keychain prompt can take a while; Chrome may have been reset meanwhile.
        if (changed := self._chrome_unavailable()) is not None:
            return changed
        try:
            kept = await self._add(plan.cookies)
        except Exception:  # noqa: BLE001 - Chrome went away mid-copy or refused DevTools
            _logger.warning("Could not add the copied cookies to the host's Chrome")
            return dataclasses.replace(
                result,
                status=COPY_FAILED,
                error="The host's Chrome stopped answering while the cookies were added, "
                "so some may not have been copied. Try again.",
            )
        copied_sites = {
            site for sites, ok in zip(plan.sites, kept, strict=True) if ok for site in sites
        }
        rejected = sorted(
            {site for sites, ok in zip(plan.sites, kept, strict=True) if not ok for site in sites}
        )
        _logger.info(
            "Copied %d of %d Chrome cookies for %d sites (asked from session %s)",
            sum(kept),
            len(plan.cookies),
            len(domains),
            session_id,
        )
        domains_copied = tuple(domain for domain in domains if domain in copied_sites)
        if every_site:
            # Totals, and at most a page of names: every site can be thousands.
            return dataclasses.replace(
                result,
                copied=sum(kept),
                domains_copied=domains_copied[:MAX_REPORTED_COPY_SITES],
                domains_rejected=tuple(rejected[:MAX_REPORTED_COPY_SITES]),
                sites_copied_total=len(domains_copied),
            )
        return dataclasses.replace(
            result,
            copied=sum(kept),
            domains_copied=domains_copied,
            domains_rejected=tuple(rejected),
        )

    def _read_rows(self, domains: Sequence[str] | None) -> tuple[CookieSource, list[CookieRow]]:
        source = self._find_source()
        # The snapshot is still encrypted, and it is gone once the rows are read.
        with tempfile.TemporaryDirectory(prefix="omnigent-cookies-") as workspace:
            copied = snapshot_cookie_files(source.cookies, Path(workspace))
            return source, read_cookie_rows(copied, domains)

    async def _add(self, cookies: list[dict[str, Any]]) -> list[bool]:
        """Add *cookies* to Chrome; for each, whether Chrome holds it afterwards.

        A batch Chrome refuses as a whole is retried one cookie at a time, so one
        cookie Chrome won't take doesn't stop the rest. Chrome may also accept a
        cookie and not keep it, which the read-back catches.
        """
        cdp = await self._connect(self._chrome.cdp_url)
        try:
            try:
                await cdp.command("Storage.setCookies", {"cookies": cookies})
            except CdpCommandError:
                for cookie in cookies:
                    with contextlib.suppress(CdpCommandError):
                        await cdp.command("Storage.setCookies", {"cookies": [cookie]})
            held = (await cdp.command("Storage.getCookies")).get("cookies", [])
        finally:
            await cdp.close()
        present = {
            (str(c.get("domain")), str(c.get("name")), str(c.get("path")), c.get("value"))
            for c in held
            if isinstance(c, dict)
        }
        return [
            (_reported_domain(cookie), cookie["name"], cookie["path"], cookie["value"]) in present
            for cookie in cookies
        ]
