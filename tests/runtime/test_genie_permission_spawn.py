"""The Genie permission mode reaches the harness through the spawn env, and only there."""

from __future__ import annotations

import logging

import pytest

from tests.runtime.test_provider_spawn_env import _make_spec

_UNSET = object()


@pytest.mark.parametrize(
    ("passed", "expected"),
    [
        ("ask-for-approval", "ask-for-approval"),
        ("approve-for-me", "approve-for-me"),
        ("full-access", "full-access"),
        # Set, not absent, so an ambient value can't reach Genie; a caller with no mode asks.
        (_UNSET, "ask-for-approval"),
        # A value that isn't a Genie mode asks too, and is logged.
        ("bypass", "ask-for-approval"),
    ],
)
def test_the_spawn_env_carries_the_genie_mode(
    caplog: pytest.LogCaptureFixture, passed: object, expected: str
) -> None:
    from omnigent.runner.app import _build_spawn_env_from_spec

    kwargs = {} if passed is _UNSET else {"genie_permission_mode": passed}
    with caplog.at_level(logging.WARNING):
        env = _build_spawn_env_from_spec(_make_spec(harness="genie"), "genie", **kwargs)

    assert env is not None
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == expected
    assert ("bypass" in caplog.text) is (passed == "bypass")


def test_the_spawn_env_tells_genie_an_automation_session_is_unattended(tmp_path) -> None:
    from omnigent.runner.app import _build_spawn_env_from_spec
    from omnigent.runner.identity import EXECUTION_SOURCE_ENV_VAR
    from omnigent.runner.resource_registry import SessionResourceRegistry

    registry = SessionResourceRegistry(terminal_registry=None)
    registry.set_execution_source("sess-auto", "automation")
    registry.set_execution_source("sess-web", "interactive")

    def _source(session_id: str) -> str | None:
        env = _build_spawn_env_from_spec(
            _make_spec(harness="genie"),
            "genie",
            cwd=tmp_path,
            session_id=session_id,
            resource_registry=registry,
            genie_permission_mode="approve-for-me",
        )
        assert env is not None
        return env.get(EXECUTION_SOURCE_ENV_VAR)

    # The genie harness reads this to refuse, not ask, when no reviewer can review.
    assert _source("sess-auto") == "automation"
    assert _source("sess-web") == "interactive"
