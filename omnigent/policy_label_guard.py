"""The session labels agent bundles and policies may not declare, seed or write.

Not the full list of server-owned labels: the session routes refuse client writes to
those separately (``_reject_server_reserved_label_seed``).
"""

from collections.abc import Iterable

from omnigent.chrome_browser_desktop_binding import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    FOREIGN_INPUT_LABEL_KEY,
    PROVENANCE_TRACKED_LABEL_KEY,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_level_cap import reject_level_cap_labels


def reject_policy_label_writes(keys: Iterable[str]) -> None:
    """Refuse a bundle's label declarations or a policy's label writes to these keys."""
    present = set(keys)
    reject_level_cap_labels(present)
    if CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY in present:
        raise OmnigentError(
            f"label {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY!r} is server-internal; only the "
            "session's owner sets it, through the Chrome browser's desktop binding route",
            code=ErrorCode.INVALID_INPUT,
        )
    for key in (FOREIGN_INPUT_LABEL_KEY, PROVENANCE_TRACKED_LABEL_KEY):
        if key in present:
            raise OmnigentError(
                f"label {key!r} is server-internal and cannot be set or cleared",
                code=ErrorCode.INVALID_INPUT,
            )
