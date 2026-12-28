"""How many helper sessions a role session runs at once, as the project's owner or Managers set it.

The value lives in a project's Factory settings (``projects.config.factory``). A project
that never set it has :data:`DEFAULT_MAX_CONCURRENT_HELPERS`. This module only defines
and reads the value: nothing here enforces it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeGuard

from omnigent.errors import ErrorCode, OmnigentError

#: The Factory settings key for the most helper sessions a role runs at once.
MAX_CONCURRENT_HELPERS_SETTING = "max_concurrent_helpers"
#: The limit a project has until an owner or Manager sets another.
DEFAULT_MAX_CONCURRENT_HELPERS = 10
#: A sanity ceiling on what an owner or Manager may set. No measured capacity sets it.
MAX_CONCURRENT_HELPERS_CEILING = 1000


def _is_valid_limit(value: object) -> TypeGuard[int]:
    # ``type`` rather than ``isinstance``: a bool is an int, and must not pass as a limit.
    return type(value) is int and 1 <= value <= MAX_CONCURRENT_HELPERS_CEILING


def max_concurrent_helpers(settings: Mapping[str, Any]) -> int:
    """The project's limit: its stored value when that is valid, else the default."""
    stored = settings.get(MAX_CONCURRENT_HELPERS_SETTING)
    return stored if _is_valid_limit(stored) else DEFAULT_MAX_CONCURRENT_HELPERS


def validate_max_concurrent_helpers(value: object) -> int:
    """*value* as a limit: a whole number from 1 to :data:`MAX_CONCURRENT_HELPERS_CEILING`.

    :raises OmnigentError: ``INVALID_INPUT`` otherwise.
    """
    if not _is_valid_limit(value):
        raise OmnigentError(
            f"{MAX_CONCURRENT_HELPERS_SETTING} must be a whole number from 1 to "
            f"{MAX_CONCURRENT_HELPERS_CEILING}",
            code=ErrorCode.INVALID_INPUT,
        )
    return value
