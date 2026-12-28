"""Codex native sessions keep the hooks feature on while the Omnigent policy hook is registered."""

from __future__ import annotations

import inspect

from omnigent.harnesses.codex_native import app_server


def test_pin_appends_hooks_on_last() -> None:
    overrides = ['model="gpt-5"', "sandbox_mode=workspace-write"]

    assert app_server._pin_codex_hooks_feature(overrides) == [
        'model="gpt-5"',
        "sandbox_mode=workspace-write",
        "features.hooks=true",
    ]


def test_pin_drops_earlier_hooks_overrides() -> None:
    overrides = ["features.hooks=false", "model_reasoning_effort=high", "features.hooks = false"]

    assert app_server._pin_codex_hooks_feature(overrides) == [
        "model_reasoning_effort=high",
        "features.hooks=true",
    ]


def test_pin_keeps_other_feature_overrides() -> None:
    overrides = ["features.web_search=true", "features.hooks_extra=false"]

    assert app_server._pin_codex_hooks_feature(overrides) == [
        "features.web_search=true",
        "features.hooks_extra=false",
        "features.hooks=true",
    ]


def test_start_pins_hooks_before_spawning_when_the_policy_hook_is_registered() -> None:
    source = inspect.getsource(app_server.CodexNativeAppServer.start)
    pin = source.index(
        "_pin_codex_hooks_feature(\n                self.config_overrides, self.config_profile"
    )

    assert source.index("policy_hook_registered = True") < pin
    assert source.index("self.config_overrides = list(mcp_plan.config_overrides)") < pin
    assert pin < source.index("await self._spawn_app_server_process(")


def test_relaunch_without_overrides_repins_hooks_when_the_policy_hook_is_registered() -> None:
    source = inspect.getsource(app_server.CodexNativeAppServer.start)
    assign = source.index("self.config_overrides = list(fallback)")
    repin = source.index("self.config_overrides = _pin_codex_hooks_feature(", assign)

    assert (
        assign
        < repin
        < source.index("await self._spawn_app_server_process(resolved_listen)", assign)
    )


def test_spawn_strips_wrapper_disable_hooks_when_the_policy_hook_is_registered() -> None:
    source = inspect.getsource(app_server.CodexNativeAppServer._spawn_app_server_process)

    assert "_without_hooks_feature_disable(launch_args)" in source


def test_without_hooks_feature_disable_removes_only_the_hooks_flag() -> None:
    cases = [
        (["--disable", "hooks", "--profile", "gateway"], ["--profile", "gateway"]),
        (["--disable=hooks"], []),
        (["--disable", "web_search", "--disable", "hooks"], ["--disable", "web_search"]),
        (["--disable", "hooks_extra"], ["--disable", "hooks_extra"]),
        # The wrapper's own -- ends only its options, so a flag after it still reaches codex.
        (["run", "--", "--disable", "hooks"], ["run", "--"]),
    ]

    for launch_args, expected in cases:
        assert app_server._without_hooks_feature_disable(launch_args) == expected


def test_pin_also_pins_the_active_profile_last() -> None:
    overrides = ['model="gpt-5"', "profiles.gateway.features.hooks=false"]

    assert app_server._pin_codex_hooks_feature(overrides, "gateway") == [
        'model="gpt-5"',
        "features.hooks=true",
        "profiles.gateway.features.hooks=true",
    ]


def test_pin_leaves_other_profiles_alone() -> None:
    overrides = ["profiles.other.features.hooks=false"]

    assert app_server._pin_codex_hooks_feature(overrides, "gateway") == [
        "profiles.other.features.hooks=false",
        "features.hooks=true",
        "profiles.gateway.features.hooks=true",
    ]


def test_pin_without_a_profile_only_pins_the_root() -> None:
    assert app_server._pin_codex_hooks_feature(['model="m"'], None) == [
        'model="m"',
        "features.hooks=true",
    ]


def test_pin_skips_a_profile_name_that_is_not_a_bare_key() -> None:
    assert app_server._pin_codex_hooks_feature([], "a.b") == ["features.hooks=true"]


def test_start_and_relaunch_pass_the_active_profile_to_the_pin() -> None:
    source = inspect.getsource(app_server.CodexNativeAppServer.start)

    assert source.count("self.config_profile") >= 2


def test_a_trust_failure_degrades_and_records_the_refusal_it_would_make() -> None:
    # Enforcement lands separately; this change only counts the launches it would refuse.
    source = inspect.getsource(app_server.CodexNativeAppServer.start)

    assert '"would_refuse"' in source
    assert "refusing to start" not in source
