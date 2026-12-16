"""The Genie permission mode reaches the harness through the spawn env, and only there."""

from __future__ import annotations

from tests.runtime.test_provider_spawn_env import _make_spec


def test_the_spawn_env_carries_a_genie_mode_passed_by_the_caller() -> None:
    from omnigent.runner.app import _build_spawn_env_from_spec

    env = _build_spawn_env_from_spec(
        _make_spec(harness="genie"), "genie", genie_permission_mode="ask-for-approval"
    )

    assert env is not None
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == "ask-for-approval"


def test_a_spawn_with_no_mode_asks_for_approval() -> None:
    from omnigent.runner.app import _build_spawn_env_from_spec

    env = _build_spawn_env_from_spec(_make_spec(harness="genie"), "genie")

    assert env is not None
    # Set, not absent, so an ambient value can't reach Genie; a caller with no mode asks.
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == "ask-for-approval"


def test_the_spawn_env_asks_for_an_unknown_genie_mode_and_logs_it(caplog) -> None:
    import logging

    from omnigent.runner.app import _build_spawn_env_from_spec

    with caplog.at_level(logging.WARNING):
        env = _build_spawn_env_from_spec(
            _make_spec(harness="genie"), "genie", genie_permission_mode="bypass"
        )

    assert env is not None
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == "ask-for-approval"
    assert "bypass" in caplog.text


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
