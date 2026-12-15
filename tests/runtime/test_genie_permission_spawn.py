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


def test_the_spawn_env_has_no_genie_mode_without_one() -> None:
    from omnigent.runner.app import _build_spawn_env_from_spec

    env = _build_spawn_env_from_spec(_make_spec(harness="genie"), "genie")

    assert env is not None
    # Set empty, not absent: an ambient value in os.environ must not reach the harness.
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == ""


def test_the_spawn_env_drops_and_logs_an_unknown_genie_mode(caplog) -> None:
    import logging

    from omnigent.runner.app import _build_spawn_env_from_spec

    with caplog.at_level(logging.WARNING):
        env = _build_spawn_env_from_spec(
            _make_spec(harness="genie"), "genie", genie_permission_mode="bypass"
        )

    assert env is not None
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == ""
    assert "bypass" in caplog.text
