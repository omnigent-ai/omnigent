"""Tests for deployment-wide release feature resolution."""

from __future__ import annotations

import dataclasses
import logging
from unittest import mock

import pytest

from omnigent.server import feature_flags
from omnigent.server.feature_flags import (
    FEATURE_DEFINITIONS,
    FEATURES_ENV_VAR,
    Feature,
    FeatureDefinition,
    FeatureFlags,
    FeatureIntent,
    harness_install_enabled,
    resolve_effective_features,
    resolve_feature_flags,
)


@pytest.mark.parametrize("environ", [{}, {FEATURES_ENV_VAR: ""}, {FEATURES_ENV_VAR: " , , "}])
def test_unset_or_empty_uses_feature_defaults(environ: dict[str, str]) -> None:
    flags = resolve_feature_flags(environ)

    assert flags.enabled_features == frozenset(
        {
            Feature.AUTOMATION_RANDOM_MINUTE,
            Feature.AUTOMATIONS,
            Feature.AUTOMATIONS_V2,
            Feature.CLAUDE_OSC_STATUS,
            Feature.CODEX_PLAN_AT_LAUNCH,
            Feature.COMPARISON_PATCH_DIFFS,
            Feature.GITHUB_READ_BUDGET,
            Feature.GRID_SESSIONS_DISPLAY_UI,
            Feature.HOST_SAVED_INPUT_SCAN,
            Feature.PEER_SESSION_MESSAGING,
            Feature.PROJECT_KANBAN,
            Feature.PROJECT_REPOSITORY_CREATION,
            Feature.REDUCED_UI_POLLING,
            Feature.SCRIPTED_SESSIONS,
            Feature.SESSION_ORCHESTRATION,
            Feature.SIBLING_SESSIONS,
            Feature.SIDEBAR_GROUPING_UI,
            Feature.SIDEBAR_WINDOWED_ROWS,
            Feature.SPACE_SHARING,
            Feature.TIMER_HOST_RETRIES,
            Feature.USER_INBOX,
            Feature.WORKFLOWS,
            Feature.WORKSPACE_CONTENT_SEARCH,
        }
    )
    assert flags.frontend_dict() == {
        "sandbox_profiles": False,
        "usage_page": False,
        "harness_install": False,
        "canvas": False,
        "import_review": False,
        "sidebar_grouping_ui": True,
        "workspace_content_search": True,
        "grid_sessions_display_ui": True,
        "automations_v2": True,
        "automation_run_history_chart": False,
        "automation_random_minute": True,
        "splittable_terminal_view_ui": False,
        "sidebar_windowed_rows": True,
        "sidebar_owner_filter_all_default": False,
        "chat_composer_codemirror": False,
        "workflows": True,
        "session_overview": False,
        "side_chat_anchors": False,
        "project_kanban": True,
        "vega_lite_charts": False,
        "project_repository_creation": True,
        "quick_pick_palette": False,
        "workspace_sidebar_v2": False,
        "spaces": False,
        "session_orchestration": True,
        "sibling_sessions": True,
        "codex_plan_at_launch": True,
        "workspace_direct_access": False,
        "workspace_api_server_access": False,
        "main_session": False,
        "default_system_prompt": False,
        "floating_composer": False,
        "factory_home_ideas": False,
        "chrome_browser": False,
        "chrome_browser_agent_tools": False,
        "shared_session_updates_socket": False,
        "reduced_ui_polling": True,
        "pull_requests_v2": False,
        "pull_request_open_in_omnigent": False,
        "pull_request_metadata_sdk": False,
        "factory": False,
        "desktop_viewer": False,
        "terminal_theme_colors": False,
        "terminal_file_upload": False,
        "comparison_patch_diffs": True,
        "github_read_budget": True,
        "inbox_subagent_read_only": False,
    }


def test_resolves_comma_separated_enabled_set() -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: " usage_page, harness_install,usage_page "})

    assert flags.enabled(Feature.USAGE_PAGE)
    assert flags.enabled(Feature.HARNESS_INSTALL)
    assert flags.enabled_names() == (
        "automation_random_minute",
        "automations",
        "automations_v2",
        "claude_osc_status",
        "codex_plan_at_launch",
        "comparison_patch_diffs",
        "github_read_budget",
        "grid_sessions_display_ui",
        "harness_install",
        "host_saved_input_scan",
        "peer_session_messaging",
        "project_kanban",
        "project_repository_creation",
        "reduced_ui_polling",
        "scripted_sessions",
        "session_orchestration",
        "sibling_sessions",
        "sidebar_grouping_ui",
        "sidebar_windowed_rows",
        "space_sharing",
        "timer_host_retries",
        "usage_page",
        "user_inbox",
        "workflows",
        "workspace_content_search",
    )


@pytest.mark.parametrize(
    "override",
    [
        "-{feature}",
        "{feature},-{feature}",
        "-{feature},{feature}",
    ],
)
@pytest.mark.parametrize(
    "feature",
    [
        "automation_random_minute",
        "automations",
        "automations_v2",
        "claude_osc_status",
        "grid_sessions_display_ui",
        "host_saved_input_scan",
        "peer_session_messaging",
        "project_kanban",
        "project_repository_creation",
        "reduced_ui_polling",
        "scripted_sessions",
        "session_orchestration",
        "sibling_sessions",
        "sidebar_grouping_ui",
        "sidebar_windowed_rows",
        "space_sharing",
        "timer_host_retries",
        "user_inbox",
        "workflows",
        "workspace_content_search",
    ],
)
def test_explicit_disable_wins_and_preserves_other_features(override: str, feature: str) -> None:
    features = override.format(feature=feature)
    flags = resolve_feature_flags({FEATURES_ENV_VAR: f"usage_page,{features}"})

    assert set(flags.enabled_names()) == {
        "automation_random_minute",
        "automations",
        "automations_v2",
        "claude_osc_status",
        "codex_plan_at_launch",
        "comparison_patch_diffs",
        "github_read_budget",
        "grid_sessions_display_ui",
        "host_saved_input_scan",
        "peer_session_messaging",
        "project_kanban",
        "project_repository_creation",
        "reduced_ui_polling",
        "scripted_sessions",
        "session_orchestration",
        "sibling_sessions",
        "sidebar_grouping_ui",
        "sidebar_windowed_rows",
        "space_sharing",
        "timer_host_retries",
        "usage_page",
        "user_inbox",
        "workflows",
        "workspace_content_search",
    } - {feature}


@pytest.mark.parametrize("feature", ["usage_page", "canvas", "claude_empty_stdin_shell"])
def test_default_off_features_can_also_be_explicitly_disabled(feature: str) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: f"{feature},-{feature}"})

    assert flags.enabled_names() == (
        "automation_random_minute",
        "automations",
        "automations_v2",
        "claude_osc_status",
        "codex_plan_at_launch",
        "comparison_patch_diffs",
        "github_read_budget",
        "grid_sessions_display_ui",
        "host_saved_input_scan",
        "peer_session_messaging",
        "project_kanban",
        "project_repository_creation",
        "reduced_ui_polling",
        "scripted_sessions",
        "session_orchestration",
        "sibling_sessions",
        "sidebar_grouping_ui",
        "sidebar_windowed_rows",
        "space_sharing",
        "timer_host_retries",
        "user_inbox",
        "workflows",
        "workspace_content_search",
    )


@pytest.mark.parametrize(
    "override",
    [
        "custom_agents_settings_ui",
        "-custom_agents_settings_ui",
        "daytona_snapshot_reactivation",
        "floating_panes",
        "-floating_panes",
        "gadgets",
        "-gadgets",
        "sidebar_saved_views",
        "-sidebar_saved_views",
    ],
)
def test_retired_feature_is_ignored_with_warning(
    override: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        flags = resolve_feature_flags({FEATURES_ENV_VAR: f"usage_page,{override}"})

    assert flags == resolve_feature_flags({FEATURES_ENV_VAR: "usage_page"})
    assert f"{override} has been retired" in caplog.text


def test_retired_gadgets_flag_never_touches_spaces() -> None:
    """The retired name's ``-gadgets`` kill switch doesn't disable ``spaces``."""
    flags = resolve_feature_flags({FEATURES_ENV_VAR: "spaces,-gadgets"})

    assert flags.enabled(Feature.SPACES)


def test_removed_harness_install_variable_fails_with_migration_hint() -> None:
    with pytest.raises(ValueError, match="OMNIGENT_FEATURES=harness_install"):
        resolve_feature_flags({"OMNIGENT_HARNESS_INSTALL_ENABLED": "1"})


def test_removed_harness_install_variable_allows_explicit_off() -> None:
    flags = resolve_feature_flags({"OMNIGENT_HARNESS_INSTALL_ENABLED": "0"})

    assert not flags.enabled(Feature.HARNESS_INSTALL)


def test_canvas_is_a_frontend_visible_feature() -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: "canvas"})

    assert flags.enabled(Feature.CANVAS)
    assert flags.frontend_dict()["canvas"] is True
    assert flags.enabled_names() == (
        "automation_random_minute",
        "automations",
        "automations_v2",
        "canvas",
        "claude_osc_status",
        "codex_plan_at_launch",
        "comparison_patch_diffs",
        "github_read_budget",
        "grid_sessions_display_ui",
        "host_saved_input_scan",
        "peer_session_messaging",
        "project_kanban",
        "project_repository_creation",
        "reduced_ui_polling",
        "scripted_sessions",
        "session_orchestration",
        "sibling_sessions",
        "sidebar_grouping_ui",
        "sidebar_windowed_rows",
        "space_sharing",
        "timer_host_retries",
        "user_inbox",
        "workflows",
        "workspace_content_search",
    )


def test_floating_composer_is_a_frontend_visible_feature() -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: "floating_composer"})
    assert flags.enabled(Feature.FLOATING_COMPOSER)
    assert flags.frontend_dict()["floating_composer"] is True


def test_chat_composer_codemirror_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.CHAT_COMPOSER_CODEMIRROR)

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "chat_composer_codemirror"})

    assert flags.enabled(Feature.CHAT_COMPOSER_CODEMIRROR)
    assert flags.frontend_dict()["chat_composer_codemirror"] is True


def test_workspace_sidebar_v2_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.WORKSPACE_SIDEBAR_V2)
    assert resolve_feature_flags({}).frontend_dict()["workspace_sidebar_v2"] is False

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "workspace_sidebar_v2"})

    assert flags.enabled(Feature.WORKSPACE_SIDEBAR_V2)
    assert flags.frontend_dict()["workspace_sidebar_v2"] is True


def test_pull_requests_v2_is_opt_in_and_does_not_follow_workspace_sidebar_v2() -> None:
    # The new sidebar rolls out on its own; the new pull request page waits for its own flag.
    assert resolve_feature_flags({}).frontend_dict()["pull_requests_v2"] is False
    sidebar_only = resolve_feature_flags({FEATURES_ENV_VAR: "workspace_sidebar_v2"})
    assert sidebar_only.frontend_dict()["pull_requests_v2"] is False

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "workspace_sidebar_v2,pull_requests_v2"})

    assert flags.enabled(Feature.PULL_REQUESTS_V2)
    assert flags.frontend_dict()["pull_requests_v2"] is True


def test_comparison_patch_diffs_is_an_on_by_default_frontend_feature() -> None:
    assert resolve_feature_flags({}).frontend_dict()["comparison_patch_diffs"] is True

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "-comparison_patch_diffs"})

    assert not flags.enabled(Feature.COMPARISON_PATCH_DIFFS)
    assert flags.frontend_dict()["comparison_patch_diffs"] is False


def test_terminal_theme_colors_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.TERMINAL_THEME_COLORS)
    assert resolve_feature_flags({}).frontend_dict()["terminal_theme_colors"] is False

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "terminal_theme_colors"})

    assert flags.enabled(Feature.TERMINAL_THEME_COLORS)
    assert flags.frontend_dict()["terminal_theme_colors"] is True


def test_terminal_file_upload_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.TERMINAL_FILE_UPLOAD)
    assert resolve_feature_flags({}).frontend_dict()["terminal_file_upload"] is False

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "terminal_file_upload"})

    assert flags.enabled(Feature.TERMINAL_FILE_UPLOAD)
    assert flags.frontend_dict()["terminal_file_upload"] is True


def test_desktop_viewer_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.DESKTOP_VIEWER)
    assert resolve_feature_flags({}).frontend_dict()["desktop_viewer"] is False

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "desktop_viewer"})

    assert flags.enabled(Feature.DESKTOP_VIEWER)
    assert flags.frontend_dict()["desktop_viewer"] is True


def test_shared_session_updates_socket_is_an_opt_in_frontend_feature() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.SHARED_SESSION_UPDATES_SOCKET)

    flags = resolve_feature_flags({FEATURES_ENV_VAR: "shared_session_updates_socket"})

    assert flags.enabled(Feature.SHARED_SESSION_UPDATES_SOCKET)
    assert flags.frontend_dict()["shared_session_updates_socket"] is True


@pytest.mark.parametrize(
    ("override", "enabled"),
    [
        ("", False),
        ("pull_requests_v2", True),
        ("pull_requests_v2,-pull_request_open_in_omnigent", False),
        ("pull_request_open_in_omnigent", True),
    ],
)
def test_pull_request_open_in_omnigent_follows_pull_requests_v2_unless_named(
    override: str, enabled: bool
) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: override})

    assert flags.enabled(Feature.PULL_REQUEST_OPEN_IN_OMNIGENT) is enabled
    assert flags.frontend_dict()["pull_request_open_in_omnigent"] is enabled


@pytest.mark.parametrize(
    ("override", "enabled"),
    [
        ("", False),
        ("serving_capacity", True),
        ("serving_capacity,-automation_deferred_starts", False),
        ("automation_deferred_starts", True),
    ],
)
def test_automation_deferred_starts_follow_serving_capacity_unless_named(
    override: str, enabled: bool
) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: override})

    assert flags.enabled(Feature.AUTOMATION_DEFERRED_STARTS) is enabled
    assert "automation_deferred_starts" not in flags.frontend_dict()


@pytest.mark.parametrize(
    ("override", "enabled"),
    [
        ("", False),
        ("serving_capacity", True),
        ("serving_capacity,-sibling_room_precheck", False),
        ("sibling_room_precheck", True),
    ],
)
def test_sibling_room_precheck_follows_serving_capacity_unless_named(
    override: str, enabled: bool
) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: override})

    assert flags.enabled(Feature.SIBLING_ROOM_PRECHECK) is enabled
    assert "sibling_room_precheck" not in flags.frontend_dict()


def test_a_following_feature_on_automatic_takes_its_policys_new_value() -> None:
    # The followed feature turning on by default carries Automatic along, but not an explicit off.
    ramped = tuple(
        dataclasses.replace(definition, default_enabled=True)
        if definition.feature is Feature.PULL_REQUESTS_V2
        else definition
        for definition in FEATURE_DEFINITIONS
    )

    assert Feature.PULL_REQUEST_OPEN_IN_OMNIGENT in resolve_effective_features(ramped, {})
    assert Feature.PULL_REQUEST_OPEN_IN_OMNIGENT not in resolve_effective_features(
        ramped, {Feature.PULL_REQUEST_OPEN_IN_OMNIGENT: FeatureIntent.OFF}
    )
    assert Feature.PULL_REQUEST_OPEN_IN_OMNIGENT not in resolve_effective_features(
        FEATURE_DEFINITIONS, {}
    )


def test_a_followed_feature_needs_a_definition_and_no_cycle() -> None:
    def definition(feature: Feature, follows: Feature) -> FeatureDefinition:
        return FeatureDefinition(
            feature=feature,
            description="",
            owner="web",
            review_by_release="0.0.0",
            follows=follows,
        )

    with pytest.raises(ValueError, match="has no definition"):
        resolve_effective_features((definition(Feature.CHROME_BROWSER, Feature.CANVAS),), {})
    cycle = (
        definition(Feature.CHROME_BROWSER, Feature.WORKSPACE_SIDEBAR_V2),
        definition(Feature.WORKSPACE_SIDEBAR_V2, Feature.CHROME_BROWSER),
    )
    with pytest.raises(ValueError, match="follows itself"):
        resolve_effective_features(cycle, {})
    # An explicit intent doesn't read what the feature follows, so it settles either case.
    on = {Feature.CHROME_BROWSER: FeatureIntent.ON}
    missing = (definition(Feature.CHROME_BROWSER, Feature.CANVAS),)
    assert resolve_effective_features(missing, on) == {Feature.CHROME_BROWSER}
    off = {Feature.WORKSPACE_SIDEBAR_V2: FeatureIntent.OFF}
    assert resolve_effective_features(cycle, off) == frozenset()


def test_sibling_sessions_explicit_enable_preserves_default_features() -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: "sibling_sessions"})
    assert flags.enabled_features == resolve_feature_flags({}).enabled_features
    assert flags.frontend_dict()["sibling_sessions"] is True


@pytest.mark.parametrize(
    ("feature", "override", "enabled", "intent"),
    [
        (Feature.FACTORY_AGENT_ROLE_MENTIONS, "", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_AGENT_ROLE_MENTIONS, "factory", True, FeatureIntent.AUTOMATIC),
        (
            Feature.FACTORY_AGENT_ROLE_MENTIONS,
            "factory,-factory_agent_role_mentions",
            False,
            FeatureIntent.OFF,
        ),
        (Feature.FACTORY_DIGEST_WRITES, "", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_DIGEST_WRITES, "factory", True, FeatureIntent.AUTOMATIC),
        (
            Feature.FACTORY_DIGEST_WRITES,
            "factory,-factory_digest_writes",
            False,
            FeatureIntent.OFF,
        ),
        (Feature.FACTORY_DIGEST_WRITES, "factory_digest_writes", True, FeatureIntent.ON),
        (Feature.FACTORY_DIGEST_WRITES, "factory,-factory", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_UNDELIVERED_NOTICES, "", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_UNDELIVERED_NOTICES, "factory", False, FeatureIntent.AUTOMATIC),
        (
            Feature.FACTORY_UNDELIVERED_NOTICES,
            "factory_undelivered_notices",
            True,
            FeatureIntent.ON,
        ),
        (Feature.FACTORY_OUTBOX_ELECTION, "", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_OUTBOX_ELECTION, "factory", False, FeatureIntent.AUTOMATIC),
        (Feature.FACTORY_OUTBOX_ELECTION, "factory_outbox_election", True, FeatureIntent.ON),
        (
            Feature.FACTORY_OUTBOX_ELECTION,
            "factory,-factory_outbox_election",
            False,
            FeatureIntent.OFF,
        ),
    ],
)
def test_factory_backend_feature_policies(
    feature: Feature, override: str, enabled: bool, intent: FeatureIntent
) -> None:
    """The deployment policy keeps explicit intents distinct from inherited defaults."""
    flags = resolve_feature_flags({FEATURES_ENV_VAR: override})
    assert flags.enabled(feature) is enabled
    assert flags.intent(feature) is intent
    assert feature.value not in flags.frontend_dict()


@pytest.mark.parametrize(
    "feature",
    [
        Feature.AUTOMATIONS,
        Feature.CLAUDE_OSC_STATUS,
        Feature.CLAUDE_EMPTY_STDIN_SHELL,
        Feature.PEER_SESSION_MESSAGING,
    ],
)
def test_backend_features_are_not_frontend_visible(feature: Feature) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: feature.value})

    assert flags.enabled(feature)
    assert feature.value in flags.enabled_names()
    assert feature.value not in flags.frontend_dict()


def test_session_orchestration_is_frontend_visible_so_trigger_templates_can_gate_on_it() -> None:
    assert resolve_feature_flags({}).frontend_dict()["session_orchestration"] is True
    disabled = resolve_feature_flags({FEATURES_ENV_VAR: "-session_orchestration"})
    assert disabled.frontend_dict()["session_orchestration"] is False


@pytest.mark.parametrize("name", ["usage-pgae", "-usage-pgae", "-", "--claude_osc_status"])
def test_unknown_feature_fails_with_known_names(name: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        resolve_feature_flags({FEATURES_ENV_VAR: name})

    message = str(exc_info.value)
    assert name in message
    assert "usage_page" in message
    assert "harness_install" in message


def test_snapshot_is_immutable_and_does_not_follow_environment_mutation() -> None:
    environ = {FEATURES_ENV_VAR: "usage_page"}
    flags = resolve_feature_flags(environ)
    environ[FEATURES_ENV_VAR] = "harness_install"

    assert flags.enabled(Feature.USAGE_PAGE)
    assert not flags.enabled(Feature.HARNESS_INSTALL)
    with pytest.raises(dataclasses.FrozenInstanceError):
        flags.enabled_features = frozenset()  # type: ignore[misc]


def test_harness_install_callable_failure_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    """A broken deployment gate cannot expose setup routes or break requests."""

    def broken_gate() -> bool:
        raise RuntimeError("gate unavailable")

    with caplog.at_level(logging.WARNING):
        assert harness_install_enabled(broken_gate) is False

    assert "harness_install gate failed" in caplog.text


def test_release_flags_have_lifecycle_metadata_and_expected_defaults() -> None:
    assert {definition.feature for definition in FEATURE_DEFINITIONS} == set(Feature)
    defaults = resolve_feature_flags({})
    for definition in FEATURE_DEFINITIONS:
        assert definition.owner
        assert definition.review_by_release
        assert defaults.enabled(definition.feature) == definition.default_enabled
    assert FeatureFlags().enabled_features == frozenset()


@pytest.mark.parametrize("enabled", [False, True])
def test_unknown_identity_flags_only_skip_provably_disabled_snapshots(enabled: bool) -> None:
    snapshot = FeatureFlags(frozenset({Feature.FACTORY}) if enabled else frozenset())
    assert snapshot.may_be_enabled(Feature.FACTORY) is enabled

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return enabled and user_id == "owner@example.test"

    class AmbientFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return enabled

    assert OwnerFlags().may_be_enabled(Feature.FACTORY)
    assert not OwnerFlags().enabled_for(Feature.FACTORY, None)
    assert AmbientFlags().may_be_enabled(Feature.FACTORY)


@pytest.mark.parametrize("master", [False, True, lambda: False, lambda: True])
@pytest.mark.parametrize(
    "claude,codex", [(False, False), (True, False), (False, True), (True, True)]
)
def test_mcp_active_harnesses(master, claude, codex):
    from omnigent.server.feature_flags import FeatureFlags, active_harnesses

    features = FeatureFlags(
        frozenset(
            feature
            for feature, enabled in [
                (Feature.MCP_DISABLED_SERVERS_CLAUDE, claude),
                (Feature.MCP_DISABLED_SERVERS_CODEX, codex),
            ]
            if enabled
        )
    )
    expected = [name for name, enabled in [("claude", claude), ("codex", codex)] if enabled]
    assert active_harnesses(master, features) == (
        expected if (master() if callable(master) else master) else []
    )


def test_mcp_gate_fails_closed():
    from omnigent.server.feature_flags import FeatureFlags, active_harnesses

    def broken():
        raise RuntimeError("SAFE unavailable")

    assert active_harnesses(broken, FeatureFlags(frozenset(Feature))) == []


def test_mcp_harness_feature_mapping_is_complete():
    from omnigent.mcp_disabled_servers import HARNESS_EXECUTORS
    from omnigent.server.feature_flags import MCP_DISABLED_SERVERS_HARNESS_FEATURES

    assert MCP_DISABLED_SERVERS_HARNESS_FEATURES.keys() == HARNESS_EXECUTORS.keys()


def test_memory_is_opt_in_and_backend_only() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.MEMORY)
    assert resolve_feature_flags({FEATURES_ENV_VAR: "memory"}).enabled(Feature.MEMORY)
    assert "memory" not in resolve_feature_flags({FEATURES_ENV_VAR: "memory"}).frontend_dict()


def test_timer_host_retries_is_on_by_default_and_backend_only() -> None:
    assert resolve_feature_flags({}).enabled(Feature.TIMER_HOST_RETRIES)
    disabled = resolve_feature_flags({FEATURES_ENV_VAR: "-timer_host_retries"})
    assert not disabled.enabled(Feature.TIMER_HOST_RETRIES)
    assert "timer_host_retries" not in disabled.frontend_dict()


def test_space_sharing_is_on_by_default_and_backend_only() -> None:
    assert resolve_feature_flags({}).enabled(Feature.SPACE_SHARING)
    disabled = resolve_feature_flags({FEATURES_ENV_VAR: "-space_sharing"})
    assert not disabled.enabled(Feature.SPACE_SHARING)
    assert "space_sharing" not in disabled.frontend_dict()


def test_the_read_budget_stamp_follows_the_flag_the_server_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import feature_flags

    # Outside a server there is nothing to stamp, so a runner or host takes the default.
    assert feature_flags.github_read_budget_stamp() is None
    for environ, stamp in [({}, True), ({FEATURES_ENV_VAR: "-github_read_budget"}, False)]:
        flags = resolve_feature_flags(environ)
        monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda flags=flags: flags)
        assert feature_flags.github_read_budget_stamp() is stamp

    def failing() -> FeatureFlags:
        raise RuntimeError("rollout service down")

    monkeypatch.setattr(feature_flags, "_serving_feature_flags", failing)
    assert feature_flags.github_read_budget_stamp() is True


def test_the_etag_reads_stamp_is_off_unless_turned_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.server import feature_flags

    assert feature_flags.github_etag_reads_stamp() is None
    for environ, stamp in [({}, False), ({FEATURES_ENV_VAR: "github_etag_reads"}, True)]:
        flags = resolve_feature_flags(environ)
        monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda flags=flags: flags)
        assert feature_flags.github_etag_reads_stamp() is stamp

    def failing() -> FeatureFlags:
        raise RuntimeError("rollout service down")

    # A failing provider stamps the default: off, which adds no calls.
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", failing)
    assert feature_flags.github_etag_reads_stamp() is False


def test_the_working_copy_snapshot_stamp_is_off_unless_turned_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import feature_flags

    assert feature_flags.working_copy_snapshot_stamp() is None
    for environ, stamp in [({}, False), ({FEATURES_ENV_VAR: "working_copy_snapshot"}, True)]:
        flags = resolve_feature_flags(environ)
        monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda flags=flags: flags)
        assert feature_flags.working_copy_snapshot_stamp() is stamp

    def failing() -> FeatureFlags:
        raise RuntimeError("rollout service down")

    monkeypatch.setattr(feature_flags, "_serving_feature_flags", failing)
    assert feature_flags.working_copy_snapshot_stamp() is False


def test_opt_in_gates_are_off_outside_a_server_and_follow_the_serving_provider() -> None:
    gates = {
        Feature.KMS_ENVELOPE_WRITES: feature_flags.kms_envelope_writes_enabled,
        Feature.IMPORT_PROGRESS: feature_flags.import_progress_enabled,
        Feature.IMPORT_CONCURRENT_SAVES: feature_flags.import_concurrent_saves_enabled,
        Feature.IMPORT_SKIP_KNOWN: feature_flags.import_skip_known_enabled,
        Feature.BOUNDED_STORE_READS: feature_flags.bounded_store_reads_enabled,
        Feature.SPACE_OPERATION_HISTORY: feature_flags.space_operation_history_enabled,
        Feature.MANAGED_RESUME_SINGLE_FLIGHT: feature_flags.managed_resume_single_flight_enabled,
        Feature.ROTATION_MOVES_SCHEDULED_TASKS: (
            feature_flags.rotation_moves_scheduled_tasks_enabled
        ),
        Feature.WORKER_TASK_CHAIN_REVIEW: feature_flags.worker_task_chain_review_enabled,
    }
    definitions = {definition.feature: definition for definition in FEATURE_DEFINITIONS}
    for feature in gates:
        assert definitions[feature].default_enabled is False
        assert definitions[feature].frontend_visible is False
        assert feature not in resolve_feature_flags({}).enabled_features

    def serving(enabled: frozenset[Feature]) -> object:
        return lambda: FeatureFlags(enabled_features=enabled)

    def broken() -> FeatureFlags:
        raise RuntimeError("no flags yet")

    with mock.patch.object(feature_flags, "_serving_feature_flags", None):
        assert not any(gate() for gate in gates.values())
    for feature in gates:
        with mock.patch.object(
            feature_flags, "_serving_feature_flags", serving(frozenset({feature}))
        ):
            assert {f: gate() for f, gate in gates.items()} == {f: f == feature for f in gates}
    with mock.patch.object(feature_flags, "_serving_feature_flags", broken):
        assert not any(gate() for gate in gates.values())
