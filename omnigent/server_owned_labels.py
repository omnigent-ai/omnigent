"""Session labels only the server writes, which agent bundles and policies may not touch."""

from collections.abc import Iterable

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_level_cap import reject_level_cap_labels

# The one desktop device whose Mac Chrome may run a session's agent browser actions,
# written only by the session owner through the Chrome browser's desktop binding route.
CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY = "omnigent.chrome_browser.desktop_device"


def reject_policy_reserved_labels(keys: Iterable[str]) -> None:
    """Refuse a bundle's label declarations or a policy's label writes to server-owned keys."""
    present = set(keys)
    reject_level_cap_labels(present)
    if CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY in present:
        raise OmnigentError(
            f"label {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY!r} is server-internal; only the "
            "session's owner sets it, through the Chrome browser's desktop binding route",
            code=ErrorCode.INVALID_INPUT,
        )
