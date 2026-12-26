"""The session labels agent bundles and policies may not declare, seed or write.

Not the full list of server-owned labels: the session routes refuse client writes to
those separately (``_reject_server_reserved_label_seed``).
"""

from collections.abc import Iterable

from omnigent.chrome_browser_desktop_binding import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    server_owned_label,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_level_cap import reject_level_cap_labels


def reject_policy_label_writes(keys: Iterable[str]) -> None:
    """Refuse a bundle's label declarations or a policy's label writes to these keys."""
    # Deferred: the conversation store imports this module's callers.
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
        ROLE_PERSON_PERMISSION_LABEL_KEY,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEYS

    role_permission_keys = {
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
        ROLE_PERSON_PERMISSION_LABEL_KEY,
    }
    present = set(keys)
    reject_level_cap_labels(present)
    if CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY in present:
        raise OmnigentError(
            f"label {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY!r} is server-internal; only the "
            "session's owner sets it, through the Chrome browser's desktop binding route",
            code=ErrorCode.INVALID_INPUT,
        )
    for key in sorted(present):
        if (
            server_owned_label(key)
            or key.casefold() in PROJECT_IDENTITY_LABEL_KEYS
            or key.casefold() in role_permission_keys
        ):
            raise OmnigentError(
                f"label {key!r} is server-internal and cannot be set or cleared",
                code=ErrorCode.INVALID_INPUT,
            )
