"""Signed-in profile detection for the Chrome browser tab.

A deployment may describe which pages mean the host's Chrome profile must be
signed in to a managed work account (:class:`ChromeBrowserProfileSetup`). The
server sends that setting to capable hosts, hosts pass it to runners as
:data:`CHROME_BROWSER_PROFILE_SETUP_ENV` (JSON), and the runner combines page
matching with the host's state file into one ``profile`` status for the tab.

Page URLs can carry document names or mail subjects, so nothing here logs a
URL or title above debug level.
"""

from __future__ import annotations

import copy
import functools
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.runner.chrome_browser_state import (
    SETUP_FAILED,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
)

_logger = logging.getLogger(__name__)

CHROME_BROWSER_PROFILE_SETUP_ENV: Final[str] = "OMNIGENT_CHROME_BROWSER_PROFILE_SETUP"

# Chrome's own managed-profile consent page. Matched only while a setting is
# present, so an empty setting turns detection fully off.
_CHROME_MANAGED_PROFILE_NOTICE: Final[re.Pattern[str]] = re.compile(
    r"chrome://managed-user-profile-notice(/.*)?"
)

ProfileStatusName = Literal["ready", "needs_setup", "setting_up", "setup_failed"]
PatternSyntax = Literal["regex", "prefix"]
_MATCH_FIELDS: Final[dict[str, str]] = {
    "setup_done_match": "setup_done_pattern",
    "needs_setup_match": "needs_setup_patterns",
    "first_setup_match": "first_setup_patterns",
}
_MAX_COPY_SIGN_IN_DOMAINS: Final[int] = 50
_MAX_PROFILE_SETUP_TEXT: Final[int] = 16_384
_MAX_PROFILE_SETUP_ITEMS: Final[int] = 256
_MAX_PROFILE_SETUP_DEPTH: Final[int] = 8
_MAX_PROFILE_PATTERNS: Final[int] = 64
_MAX_PROFILE_PATTERN_LENGTH: Final[int] = 4_096
_DOMAIN_LABEL: Final[re.Pattern[str]] = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SINGLE_LABEL_DOMAINS: Final[frozenset[str]] = frozenset({"localhost"})
# Common shared suffixes, under which unrelated sites live. Not the whole public
# suffix list: a typo here would copy every site under the suffix.
_SHARED_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk",
        "com.au", "net.au", "org.au", "edu.au", "gov.au",
        "co.nz", "org.nz", "co.jp", "ne.jp", "or.jp", "ac.jp", "co.kr", "or.kr",
        "co.in", "net.in", "org.in", "co.za", "org.za", "co.il", "org.il",
        "com.br", "net.br", "org.br", "com.cn", "net.cn", "org.cn", "com.mx",
        "com.sg", "com.hk", "com.tw", "com.tr", "com.ar", "com.co", "com.my",
        "github.io", "gitlab.io", "herokuapp.com", "appspot.com", "blogspot.com",
        "azurewebsites.net", "cloudfront.net", "firebaseapp.com", "web.app",
        "netlify.app", "vercel.app", "pages.dev", "workers.dev", "s3.amazonaws.com",
    }
)  # fmt: skip


def normalize_sign_in_domain(value: str) -> str:
    """Return *value* as a lowercase bare domain, like ``example.com``.

    A domain stands for itself and its subdomains when cookies are copied, so
    it takes no scheme, port, path or wildcard. It must have at least two
    labels (``localhost`` aside), so copying can't take a whole top-level
    domain like ``com``, and isn't one of a few common shared suffixes such as
    ``co.uk`` or ``github.io``. An IPv4 address must be complete, since it matches
    only itself. Names are encoded as Chrome stores them (UTS #46).

    :raises ValueError: If *value* isn't a bare domain.
    """
    domain = value.strip().lower()
    if not domain:
        raise ValueError("a domain is empty")
    if any(mark in domain for mark in ("://", "/", "*", ":", "@", "?", "#")) or any(
        char.isspace() for char in domain
    ):
        raise ValueError(f"{domain!r} isn't a bare domain like example.com")
    # From httpx, a core dependency; Chrome encodes names the same way (UTS #46).
    import idna

    try:
        domain = idna.encode(domain, uts46=True).decode("ascii")
    except (idna.IDNAError, UnicodeError) as exc:
        raise ValueError(f"{domain!r} isn't a valid domain") from exc
    labels = domain.split(".")
    if all(label.isdigit() for label in labels) and (
        len(labels) != 4 or any(int(label) > 255 for label in labels)
    ):
        raise ValueError(f"{domain!r} isn't a complete IPv4 address")
    if len(domain) > 253 or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels):
        raise ValueError(f"{domain!r} isn't a valid domain")
    if len(labels) < 2 and domain not in _SINGLE_LABEL_DOMAINS:
        raise ValueError(f"{domain!r} is a top-level domain; give a site's domain")
    if domain in _SHARED_SUFFIXES:
        raise ValueError(f"{domain!r} is shared by many sites; give a site's own domain")
    return domain


def normalize_sign_in_domains(values: Sequence[str]) -> list[str]:
    """Normalize each of *values* (:func:`normalize_sign_in_domain`), dropping repeats.

    :raises ValueError: If one isn't a bare domain, or there are too many.
    """
    domains = list(dict.fromkeys(normalize_sign_in_domain(value) for value in values))
    if len(domains) > _MAX_COPY_SIGN_IN_DOMAINS:
        raise ValueError(f"at most {_MAX_COPY_SIGN_IN_DOMAINS} domains")
    return domains


class ChromeBrowserProfileSetup(BaseModel):
    """Which pages mean the host's Chrome profile needs a managed sign-in.

    By default every pattern is a Python regular expression matched against the
    WHOLE page URL with :func:`re.fullmatch`, so ``https://sso\\.example\\.com/.*``
    does not match ``https://sso.example.com.evil.test/``. A field whose
    ``*_match`` is ``"prefix"`` holds plain addresses instead, matched as prefixes
    (:func:`address_prefix_matches`).

    Settings, including forward-compatible JSON extras, are limited to 256 items,
    eight nesting levels and 16,384 text characters. Each pattern list has at most
    64 entries, and each pattern or start URL has at most 4,096 characters.
    """

    # Keys a newer version understands are kept, so passing the setting on keeps them.
    model_config = ConfigDict(extra="allow", frozen=True)

    setup_start_url: str | None = Field(
        default=None, min_length=1, max_length=_MAX_PROFILE_PATTERN_LENGTH
    )
    """Opened in the visible setup window to start setup. Without it, the setting
    only lists :attr:`copy_sign_in_domains`, and the tab covers no page."""
    setup_done_pattern: str | None = Field(default=None, max_length=_MAX_PROFILE_PATTERN_LENGTH)
    """A page that loads only for a fully signed-in profile."""
    needs_setup_patterns: list[str] = Field(default=[], max_length=_MAX_PROFILE_PATTERNS)
    """Pages meaning the profile needs setup, before or after setup."""
    first_setup_patterns: list[str] = Field(default=[], max_length=_MAX_PROFILE_PATTERNS)
    """Pages meaning "needs setup" only until setup has completed once."""
    setup_done_match: PatternSyntax = "regex"
    """How ``setup_done_pattern`` matches: a regex, or a plain address prefix."""
    needs_setup_match: PatternSyntax = "regex"
    """How ``needs_setup_patterns`` match."""
    first_setup_match: PatternSyntax = "regex"
    """How ``first_setup_patterns`` match."""
    copy_sign_in_domains: list[str] = []
    """Bare domains "Add sign-ins…" > "Copy from my Chrome" starts with; each
    covers itself, its subdomains and its parents' domain cookies."""

    @field_validator("copy_sign_in_domains")
    @classmethod
    def _check_domains(cls, value: list[str]) -> list[str]:
        return normalize_sign_in_domains(value)

    @model_validator(mode="before")
    @classmethod
    def _normalize_prefixes(cls, data: Any) -> Any:
        """Check prefix-mode addresses and lower-case their scheme and host, as Chrome does."""
        if not isinstance(data, Mapping):
            return data
        _check_profile_setup_size(data)
        normalized = dict(data)
        for match_field, patterns_field in _MATCH_FIELDS.items():
            value = normalized.get(patterns_field)
            if normalized.get(match_field) != "prefix" or value is None:
                continue
            if isinstance(value, str):
                normalized[patterns_field] = _normalized_prefix(value, patterns_field)
            elif isinstance(value, list):
                normalized[patterns_field] = [
                    _normalized_prefix(item, patterns_field) if isinstance(item, str) else item
                    for item in value
                ]
        return normalized

    @model_validator(mode="after")
    def _check_patterns(self) -> ChromeBrowserProfileSetup:
        if self.setup_start_url is None and not self.copy_sign_in_domains:
            raise ValueError("setup_start_url is required unless copy_sign_in_domains is set")
        for match_field, patterns_field in _MATCH_FIELDS.items():
            if any(
                len(pattern) > _MAX_PROFILE_PATTERN_LENGTH
                for pattern in _field_patterns(self, patterns_field)
            ):
                raise ValueError(f"{patterns_field} entries must be at most 4096 characters")
            if getattr(self, match_field) != "regex":
                continue
            for pattern in _field_patterns(self, patterns_field):
                try:
                    re.compile(pattern)
                # Huge repeat counts overflow, and deep nesting recurses too far.
                except (re.error, OverflowError, RecursionError) as exc:
                    raise ValueError(f"{patterns_field} isn't a valid regular expression") from exc
        return self

    def needs_setup(self, url: str, *, setup_completed: bool) -> bool:
        """Whether a page at *url* means the profile needs setup.

        :param url: The page's full URL.
        :param setup_completed: Whether this profile has finished setup before;
            ``first_setup_patterns`` stop matching once it has.
        """
        if _matches_any(self.needs_setup_patterns, url, self.needs_setup_match):
            return True
        return not setup_completed and _matches_any(
            self.first_setup_patterns, url, self.first_setup_match
        )

    def is_done_page(self, url: str) -> bool:
        """Whether *url* is the page that loads only for a fully signed-in profile."""
        done = self.setup_done_pattern
        return done is not None and _matches_any([done], url, self.setup_done_match)

    def regex_only(self) -> ChromeBrowserProfileSetup:
        """The same setting with every prefix field written as an equivalent regex.

        For hosts that predate ``*_match``, which read every pattern as a regex.
        """
        update: dict[str, Any] = {}
        for match_field, patterns_field in _MATCH_FIELDS.items():
            if getattr(self, match_field) != "prefix":
                continue
            value = getattr(self, patterns_field)
            update[match_field] = "regex"
            if isinstance(value, str):
                update[patterns_field] = prefix_regex(value)
            elif value is not None:
                update[patterns_field] = [prefix_regex(prefix) for prefix in value]
        return self.model_copy(update=update) if update else self

    @property
    def guides_sign_in(self) -> bool:
        """Whether the setting has a start page, so the tab may cover pages and run setup."""
        return self.setup_start_url is not None

    def to_json_object(self) -> dict[str, Any]:
        """The setting as JSON, leaving out keys still at their default that older peers lack.

        A peer that predates ``*_match`` or ``copy_sign_in_domains`` then sees
        exactly the keys it knows.
        """
        return copy.deepcopy(self._json_object)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Copy the setting without inheriting another instance's prepared JSON."""
        copied = super().model_copy(update=update, deep=deep)
        copied.__dict__.pop("_json_object", None)
        return copied

    @functools.cached_property
    def _json_object(self) -> dict[str, Any]:
        payload = self.model_dump(mode="json")
        for match_field in _MATCH_FIELDS:
            if payload.get(match_field) == "regex":
                payload.pop(match_field)
        if not payload.get("copy_sign_in_domains"):
            payload.pop("copy_sign_in_domains", None)
        if payload.get("setup_start_url") is None:
            payload.pop("setup_start_url", None)
        return payload


def _check_profile_setup_size(data: Mapping[str, Any]) -> None:
    """Bound serialization of known fields and JSON extras, including nested containers."""
    remaining_text = _MAX_PROFILE_SETUP_TEXT
    remaining_items = _MAX_PROFILE_SETUP_ITEMS
    pending: list[tuple[Any, int]] = [(data, 0)]
    while pending:
        value, depth = pending.pop()
        remaining_items -= 1
        if remaining_items < 0 or depth > _MAX_PROFILE_SETUP_DEPTH:
            raise ValueError("profile setup has too many items or nesting levels")
        if isinstance(value, str):
            remaining_text -= len(value)
            if remaining_text < 0:
                raise ValueError("profile setup text must be at most 16384 characters in total")
        elif isinstance(value, Mapping):
            if len(value) * 2 > remaining_items - len(pending):
                raise ValueError("profile setup has too many items")
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("profile setup keys must be strings")
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif isinstance(value, (list, tuple)):
            if len(value) > remaining_items - len(pending):
                raise ValueError("profile setup has too many items")
            pending.extend((item, depth + 1) for item in value)
        elif isinstance(value, int):
            if value.bit_length() > 64:
                raise ValueError("profile setup integers must fit within 64 bits")
        elif value is not None and not isinstance(value, (bool, float)):
            raise ValueError("profile setup extras must contain only JSON values")


def profile_setup_error(exc: ValidationError) -> str:
    """One line saying why a profile setup setting is invalid, to show its author."""
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "invalid value")).removeprefix("Value error, ")
    return f"{field}: {message}" if field else message


@functools.cache
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


def _field_patterns(setting: ChromeBrowserProfileSetup, patterns_field: str) -> list[str]:
    value = getattr(setting, patterns_field)
    return [] if value is None else [value] if isinstance(value, str) else list(value)


def _normalized_prefix(prefix: str, patterns_field: str) -> str:
    """*prefix* with its scheme and host lower-cased; it must be an http(s) address with a host."""
    prefix = prefix.strip()
    scheme, separator, rest = prefix.partition("://")
    try:
        host = urlsplit(prefix).netloc
    except ValueError:
        host = ""
    if not separator or scheme.lower() not in {"http", "https"} or not host:
        raise ValueError(f"{patterns_field} needs http:// or https:// addresses with a host")
    return f"{scheme.lower()}://{host.lower()}{rest[len(host) :]}"


def _is_bare_origin(prefix: str) -> bool:
    parts = urlsplit(prefix)
    return bool(parts.scheme and parts.netloc) and not (
        parts.path or parts.query or parts.fragment or prefix.endswith(("?", "#"))
    )


def prefix_regex(prefix: str) -> str:
    """A full-match regex that matches what :func:`address_prefix_matches` does for *prefix*."""
    prefix = prefix.strip()
    escaped = re.escape(prefix)
    return f"{escaped}(?:[/?#].*)?" if _is_bare_origin(prefix) else f"{escaped}.*"


def address_prefix_matches(prefix: str, url: str) -> bool:
    """Whether *url* starts with the plain address *prefix*.

    A prefix that is a bare origin, like ``https://sso.example.com``, must end at
    the host, so it doesn't match ``https://sso.example.com.evil.test/``.
    """
    prefix = prefix.strip()
    if not prefix or not url.startswith(prefix):
        return False
    rest = url[len(prefix) :]
    if not rest:
        return True
    try:
        bare_origin = _is_bare_origin(prefix)
    except ValueError:
        # Settings are checked when read, so only a hand-built one gets here.
        return False
    return not bare_origin or rest[0] in "/?#"


def _matches_any(patterns: Sequence[str], url: str, syntax: PatternSyntax = "regex") -> bool:
    if syntax == "prefix":
        return any(address_prefix_matches(pattern, url) for pattern in patterns)
    return any(_compiled(pattern).fullmatch(url) for pattern in patterns)


@functools.cache
def parse_profile_setup(raw: str | None) -> ChromeBrowserProfileSetup | None:
    """Parse the setting's JSON; ``None`` (feature off) when blank or invalid.

    Invalid JSON, a wrong shape, or a pattern that isn't a valid regex turns the
    feature off with one warning per distinct value.
    """
    if raw is None or not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    # Deeply nested JSON raises RecursionError rather than a ValueError.
    except (ValueError, RecursionError):
        _logger.warning("Ignoring the Chrome browser profile setup setting: it isn't valid JSON")
        return None
    if payload is None or payload == {}:
        return None
    try:
        setting = ChromeBrowserProfileSetup.model_validate(payload)
    # Compiling a pattern can also overflow (huge repeat counts) or recurse too deeply.
    except (ValidationError, re.error, OverflowError, RecursionError):
        _logger.warning(
            "Ignoring the Chrome browser profile setup setting: it doesn't have the expected shape"
        )
        return None
    # Unknown keys are kept for newer versions, but a misspelt key would leave
    # detection partly off with no other sign.
    unknown = sorted(setting.model_extra or {})
    if unknown:
        _logger.info(
            "Chrome browser profile setup setting has unknown keys: %s", ", ".join(unknown)
        )
    return setting


def configured_profile_setup(
    environ: Mapping[str, str] | None = None,
) -> ChromeBrowserProfileSetup | None:
    """The setting from :data:`CHROME_BROWSER_PROFILE_SETUP_ENV`, or ``None`` when off."""
    return parse_profile_setup(
        (environ if environ is not None else os.environ).get(CHROME_BROWSER_PROFILE_SETUP_ENV)
    )


class ProfileStateReader:
    """Re-reads the host's state file only when it changed on disk.

    No file (bring-your-own Chrome, or a host that hasn't written it) reads as
    the empty state, so detection works from page matching alone.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._signature: tuple[int, int, int] | None = None
        self._state = ChromeBrowserState()

    def read(self) -> tuple[ChromeBrowserState, bool]:
        """Return the current state and whether it changed since the last read."""
        if self._path is None:
            return self._state, False
        try:
            stat = self._path.stat()
        except OSError:
            signature = None
        else:
            # Every write is an os.replace, so the inode changes even when
            # mtime and size don't on a coarse filesystem.
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return self._state, False
        self._signature = signature
        try:
            state = read_state(self._path) if signature is not None else ChromeBrowserState()
        except ValueError:
            # E.g. a file that isn't UTF-8; it must not end the viewer's session.
            _logger.debug("Ignoring an unreadable Chrome browser state file", exc_info=True)
            state = ChromeBrowserState()
        changed = state != self._state
        self._state = state
        return state, changed


@dataclass(frozen=True)
class ProfileStatus:
    """One ``profile`` message for the viewer."""

    status: ProfileStatusName
    message: str | None = None
    started_by_session: str | None = None
    close_when_done: bool = False

    def to_message(self) -> dict[str, str | bool]:
        message: dict[str, str | bool] = {"type": "profile", "status": self.status}
        if self.message:
            message["message"] = self.message
        if self.started_by_session:
            message["started_by_session"] = self.started_by_session
        if self.close_when_done:
            message["close_when_done"] = True
        return message

    @classmethod
    def setting_up(cls, setup: ChromeBrowserSetup) -> ProfileStatus:
        """The status for the host's running *setup*."""
        return cls(
            "setting_up",
            message=setup.message,
            started_by_session=setup.started_by_session,
            close_when_done=setup.close_when_done,
        )


def page_needs_setup(
    url: str, setting: ChromeBrowserProfileSetup | None, *, setup_completed: bool
) -> bool:
    """Whether a page at *url* means the profile needs setup; never without a start page."""
    if setting is None or not setting.guides_sign_in:
        return False
    if _CHROME_MANAGED_PROFILE_NOTICE.fullmatch(url):
        return True
    return setting.needs_setup(url, setup_completed=setup_completed)


def profile_status(
    url: str, setting: ChromeBrowserProfileSetup | None, state: ChromeBrowserState
) -> ProfileStatus:
    """Combine the shown page and the host's state file into one status.

    A running setup holds Chrome for every session, so it wins over the page. A
    failed setup is reported only while the page still needs setup; otherwise
    the page itself is usable. Without a setting that has a start page, the status
    is always ``ready``.
    """
    if setting is None or not setting.guides_sign_in:
        return ProfileStatus("ready")
    if state.setup.state == SETUP_RUNNING:
        return ProfileStatus.setting_up(state.setup)
    setup_completed = state.setup_completed_at is not None
    if not page_needs_setup(url, setting, setup_completed=setup_completed):
        return ProfileStatus("ready")
    if state.setup.state == SETUP_FAILED:
        return ProfileStatus("setup_failed", message=state.setup.message)
    return ProfileStatus("needs_setup")
