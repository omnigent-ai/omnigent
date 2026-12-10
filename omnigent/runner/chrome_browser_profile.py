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

import functools
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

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


class ChromeBrowserProfileSetup(BaseModel):
    """Which pages mean the host's Chrome profile needs a managed sign-in.

    Every pattern is a Python regular expression matched against the WHOLE page
    URL with :func:`re.fullmatch`, so ``https://sso\\.example\\.com/.*`` does not
    match ``https://sso.example.com.evil.test/``.
    """

    # Keys a newer version understands are kept, so passing the setting on keeps them.
    model_config = ConfigDict(extra="allow", frozen=True)

    setup_start_url: str = Field(min_length=1)
    """Opened in the visible setup window to start setup."""
    setup_done_pattern: str | None = None
    """Full-match regex for a page that loads only for a fully signed-in profile."""
    needs_setup_patterns: list[str] = []
    """Full-match regexes meaning the profile needs setup, before or after setup."""
    first_setup_patterns: list[str] = []
    """Full-match regexes meaning "needs setup" only until setup has completed once."""

    @field_validator("setup_done_pattern")
    @classmethod
    def _compile_done_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            re.compile(value)
        return value

    @field_validator("needs_setup_patterns", "first_setup_patterns")
    @classmethod
    def _compile_patterns(cls, value: list[str]) -> list[str]:
        for pattern in value:
            re.compile(pattern)
        return value

    def needs_setup(self, url: str, *, setup_completed: bool) -> bool:
        """Whether a page at *url* means the profile needs setup.

        :param url: The page's full URL.
        :param setup_completed: Whether this profile has finished setup before;
            ``first_setup_patterns`` stop matching once it has.
        """
        if _matches_any(self.needs_setup_patterns, url):
            return True
        return not setup_completed and _matches_any(self.first_setup_patterns, url)


@functools.cache
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


def _matches_any(patterns: Sequence[str], url: str) -> bool:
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
    """Whether a page at *url* means the profile needs setup; never without a setting."""
    if setting is None:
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
    the page itself is usable. Without a setting the status is always ``ready``.
    """
    if setting is None:
        return ProfileStatus("ready")
    if state.setup.state == SETUP_RUNNING:
        return ProfileStatus.setting_up(state.setup)
    setup_completed = state.setup_completed_at is not None
    if not page_needs_setup(url, setting, setup_completed=setup_completed):
        return ProfileStatus("ready")
    if state.setup.state == SETUP_FAILED:
        return ProfileStatus("setup_failed", message=state.setup.message)
    return ProfileStatus("needs_setup")
