"""The helper limit a project's owner or Managers set: its default, and which values it accepts."""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.helper_limit import (
    DEFAULT_MAX_CONCURRENT_HELPERS,
    MAX_CONCURRENT_HELPERS_CEILING,
    MAX_CONCURRENT_HELPERS_SETTING,
    max_concurrent_helpers,
    validate_max_concurrent_helpers,
)

#: Values just outside the range, and values of the wrong type; a bool is an int in Python.
REFUSED = [0, -1, MAX_CONCURRENT_HELPERS_CEILING + 1, True, False, "5", 4.0, None]


def test_a_project_without_a_stored_limit_gets_the_default() -> None:
    assert max_concurrent_helpers({}) == DEFAULT_MAX_CONCURRENT_HELPERS == 10


@pytest.mark.parametrize(
    "value", [1, DEFAULT_MAX_CONCURRENT_HELPERS, MAX_CONCURRENT_HELPERS_CEILING]
)
def test_a_whole_number_from_one_to_the_ceiling_is_the_limit(value: int) -> None:
    assert validate_max_concurrent_helpers(value) == value
    assert max_concurrent_helpers({MAX_CONCURRENT_HELPERS_SETTING: value}) == value


@pytest.mark.parametrize("value", REFUSED)
def test_anything_else_is_refused_and_a_stored_one_reads_as_the_default(value: object) -> None:
    with pytest.raises(OmnigentError) as refused:
        validate_max_concurrent_helpers(value)
    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert max_concurrent_helpers({MAX_CONCURRENT_HELPERS_SETTING: value}) == 10
