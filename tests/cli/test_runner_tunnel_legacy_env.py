"""The server still honours the legacy binding-token variable, as a derived runner id."""

from __future__ import annotations

import logging

import pytest

from omnigent.cli import _runner_tunnel_runner_ids_from_env
from omnigent.runner.identity import (
    LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR,
    LEGACY_RUNNER_TUNNEL_TOKEN_REMOVAL_RELEASE,
    RUNNER_TUNNEL_ALLOWED_RUNNER_ID_ENV_VAR,
    token_bound_runner_id,
)

_LEGACY_TOKEN = "legacy-binding-canary"
_CURRENT_ID = "runner_token_current_canary"


def test_the_legacy_variable_alone_admits_its_derived_id_and_is_removed() -> None:
    """Older launchers keep working: the token becomes its id, and the token leaves the env."""
    environ = {LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR: _LEGACY_TOKEN}

    runner_ids = _runner_tunnel_runner_ids_from_env(environ)

    assert runner_ids == frozenset({token_bound_runner_id(_LEGACY_TOKEN)})
    assert LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR not in environ


def test_both_variables_union_their_ids() -> None:
    """With both set, the server admits both runners."""
    environ = {
        LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR: _LEGACY_TOKEN,
        RUNNER_TUNNEL_ALLOWED_RUNNER_ID_ENV_VAR: _CURRENT_ID,
    }

    runner_ids = _runner_tunnel_runner_ids_from_env(environ)

    assert runner_ids == frozenset({token_bound_runner_id(_LEGACY_TOKEN), _CURRENT_ID})
    assert LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR not in environ


def test_the_current_variable_alone_is_unchanged() -> None:
    """The new variable works on its own, with no deprecation handling."""
    environ = {RUNNER_TUNNEL_ALLOWED_RUNNER_ID_ENV_VAR: _CURRENT_ID}

    assert _runner_tunnel_runner_ids_from_env(environ) == frozenset({_CURRENT_ID})


def test_neither_variable_leaves_the_allow_list_open() -> None:
    """With no allow-list configured the server keeps its open remote posture."""
    assert _runner_tunnel_runner_ids_from_env({}) is None


def test_the_legacy_use_logs_a_deprecation_naming_the_replacement_and_release(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning names the replacement variable and the removal release.

    :param caplog: Pytest log capture fixture.
    """
    caplog.set_level(logging.WARNING)

    _runner_tunnel_runner_ids_from_env({LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR: _LEGACY_TOKEN})

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR in message
        and RUNNER_TUNNEL_ALLOWED_RUNNER_ID_ENV_VAR in message
        and LEGACY_RUNNER_TUNNEL_TOKEN_REMOVAL_RELEASE in message
        for message in messages
    ), messages
    assert _LEGACY_TOKEN not in " ".join(messages), "the token never reaches a log line"


def test_the_removal_release_is_the_next_minor_after_the_package_version() -> None:
    """The deprecation names the next minor after the version in pyproject.toml."""
    assert LEGACY_RUNNER_TUNNEL_TOKEN_REMOVAL_RELEASE == "0.26.0"


def test_a_blank_legacy_variable_is_ignored_but_still_removed() -> None:
    """An empty legacy value is no allow-list entry, and it is removed from the environment."""
    environ = {LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR: "   "}

    assert _runner_tunnel_runner_ids_from_env(environ) is None
    assert LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR not in environ
