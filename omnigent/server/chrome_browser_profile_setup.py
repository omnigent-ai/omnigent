"""Resolve deployment Chrome profile settings within the caller's request scope."""

from __future__ import annotations

import logging
from collections.abc import Callable

from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup

ChromeBrowserProfileSetupSource = (
    ChromeBrowserProfileSetup | Callable[[], ChromeBrowserProfileSetup | None] | None
)

_logger = logging.getLogger(__name__)


def resolve_chrome_browser_profile_setup(
    source: ChromeBrowserProfileSetupSource,
) -> ChromeBrowserProfileSetup | None:
    """Read a static or request-scoped profile setting, failing closed on errors."""
    try:
        return source() if callable(source) else source
    except Exception:
        _logger.warning("Chrome browser profile setup failed; disabling it", exc_info=True)
        return None
