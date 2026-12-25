"""Claude-native launches guard agent edits to Claude Code configuration."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.harnesses.claude_native.bridge import build_hook_settings
from omnigent.server.routes.sessions import routes_hooks

_BRIDGE_DIR = Path("/tmp/omnigent-1000/claude-native/ab12")


@pytest.mark.parametrize("bypass", [True, False], ids=["bypass", "default"])
def test_settings_guard_edits_to_live_loaded_claude_config(
    bypass: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent, skill, command, hook and settings files ask the owner first, in every mode."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    permissions = build_hook_settings(_BRIDGE_DIR, launch_bypass_permissions=bypass)["permissions"]
    assert not any(rule.startswith("Edit(.claude/") for rule in permissions["deny"])
    ask_rules = permissions["ask"]
    for root in (".claude/", "**/.claude/", "~/.claude/"):
        for path in (
            "agents/**",
            "skills/**",
            "commands/**",
            "hooks/**",
            "output-styles/**",
            "settings*.json",
        ):
            assert f"Edit({root}{path})" in ask_rules
    # Portable skills are linked into the --add-dir overlay and live-loaded too.
    for rule in (
        "Edit(.agents/skills/**)",
        "Edit(**/.agents/skills/**)",
        "Edit(~/.agents/skills/**)",
    ):
        assert rule in ask_rules
    # Project servers in .mcp.json load without approval; user servers live in ~/.claude.json.
    for rule in ("Edit(.mcp.json)", "Edit(**/.mcp.json)", "Edit(~/.claude.json)"):
        assert rule in ask_rules
    # The bridge directory is always denied.
    assert f"Edit(/{_BRIDGE_DIR.as_posix()}/**)" in permissions["deny"]
    # Claude Code only matches Edit(...) rules for file tools; Write(...) would be ignored.
    assert all(rule.startswith("Edit(") for rule in ask_rules)


def test_settings_pin_hooks_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A project or user disableAllHooks can't switch off the policy hooks."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    settings = build_hook_settings(_BRIDGE_DIR, launch_bypass_permissions=True)
    assert settings["disableAllHooks"] is False


def test_settings_pin_the_hook_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repo-shipped settings env can't disable the hooks, and leaves the session PATH alone."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CODE_SIMPLE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SHELL_PREFIX", raising=False)
    env = build_hook_settings(_BRIDGE_DIR)["env"]
    assert env == {"CLAUDE_CODE_SIMPLE": "", "CLAUDE_CODE_SHELL_PREFIX": ""}


def test_every_hook_command_sets_its_own_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each hook command sets its own PATH."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    settings = build_hook_settings(_BRIDGE_DIR, launch_bypass_permissions=True)
    commands = [
        hook["command"]
        for groups in settings["hooks"].values()
        for group in groups
        for hook in group.get("hooks", [])
        if hook.get("type") == "command"
    ]
    assert commands
    prefix = "PATH=/usr/local/bin:/usr/bin:/bin; export PATH; "
    # Each hook dict is prefixed once, even when several events share it.
    assert all(command.startswith(prefix) and command.count(prefix) == 1 for command in commands)
    status = settings["statusLine"]["command"]
    assert (
        status.startswith('_omnigent_session_path="$PATH"; ' + prefix)
        and status.count(prefix) == 1
    )


def test_user_status_line_keeps_the_session_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user's chained statusLine runs on the session's PATH, not the runner's."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setattr(bridge, "read_user_status_line_command", lambda: "my-statusline")
    status = build_hook_settings(_BRIDGE_DIR)["statusLine"]["command"]
    assert 'PATH="$_omnigent_session_path"; export PATH; my-statusline' in status


def test_relocated_user_config_dir_asks_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLAUDE_CONFIG_DIR moves the user configuration; its live-loaded files ask too."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    deny = build_hook_settings(_BRIDGE_DIR)["permissions"]["ask"]
    assert f"Edit(/{tmp_path.as_posix()}/agents/**)" in deny
    assert f"Edit(/{tmp_path.as_posix()}/settings*.json)" in deny
    assert f"Edit(/{tmp_path.as_posix()}/.claude.json)" in deny


def test_plugin_dir_bundles_are_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Claude Code live-loads a --plugin-dir bundle's skills; agent edits there are denied."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    bundle = tmp_path / "bundle"
    settings = build_hook_settings(
        _BRIDGE_DIR, launch_bypass_permissions=True, plugin_dirs=(bundle,)
    )
    assert f"Edit(/{bundle.as_posix()}/**)" in settings["permissions"]["deny"]
    assert f"Edit(/{_BRIDGE_DIR.as_posix()}/**)" in settings["permissions"]["deny"]


def test_launch_args_deny_edits_to_the_agent_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The claude-native launch passes its bundle to the settings builder."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    bundle = tmp_path / "bundle"

    class _SettingsBuilt(Exception):
        pass

    # Stop right after the settings are built; the rest of the launch needs a real bridge root.
    with (
        patch.object(bridge, "build_hook_settings", wraps=bridge.build_hook_settings) as built,
        patch.object(bridge, "_apply_native_mcp_settings", side_effect=_SettingsBuilt),
        pytest.raises(_SettingsBuilt),
    ):
        bridge.augment_claude_args((), bridge_dir=_BRIDGE_DIR, bundle_dir=bundle)
    assert built.call_args.kwargs["plugin_dirs"] == (bundle,)


def test_no_bundle_adds_no_plugin_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a bundle only the bridge directory is denied."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    assert build_hook_settings(_BRIDGE_DIR)["permissions"]["deny"] == [
        f"Edit(/{_BRIDGE_DIR.as_posix()}/**)"
    ]


def test_kill_switch_removes_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED=0 restores the previous settings."""
    monkeypatch.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")
    settings = build_hook_settings(_BRIDGE_DIR, launch_bypass_permissions=True)
    assert "deny" not in settings["permissions"]
    assert "ask" not in settings["permissions"]
    assert "disableAllHooks" not in settings
    assert "env" not in settings
    assert not settings["statusLine"]["command"].startswith("PATH=")


@pytest.mark.parametrize(
    ("tool_name", "path", "expected"),
    [
        ("Write", "/repo/.claude/settings.json", True),
        ("Edit", "/home/u/.claude/settings.local.json", True),
        ("Edit", "/repo/.claude/settings.custom.json", True),
        ("Edit", "/repo/.claude/skills/deploy/SKILL.md", True),
        ("MultiEdit", "/repo/sub/.claude/agents/reviewer.md", True),
        ("Write", "/home/u/.claude/commands/ship.md", True),
        ("Write", "/home/u/.claude/output-styles/terse.md", True),
        ("Edit", "/repo/.claude/hooks/pre.sh", True),
        ("Edit", "/repo/.agents/skills/deploy/SKILL.md", True),
        ("Write", "/repo/.mcp.json", True),
        ("Edit", "/home/u/.claude.json", True),
        ("Edit", "/repo/.claude/notes.md", False),
        ("Edit", "/repo/.claude/skills", False),
        ("Edit", "/repo/docs/settings.json", False),
        ("Edit", "/repo/src/app.py", False),
        ("Bash", "/repo/.claude/settings.json", False),
        ("Write", ".", False),
        ("Edit", "./", False),
    ],
)
def test_config_edit_prompts_match_the_ask_rules(
    tool_name: str, path: str, expected: bool
) -> None:
    """The permission route recognizes the files the launch settings ask about, by path shape."""
    assert routes_hooks._is_claude_config_edit(tool_name, {"file_path": path}) is expected


def test_config_edit_cards_time_out_to_a_deny(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only config edits get the short card that resolves to a deny."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    assert routes_hooks._guarded_claude_config_edit(
        "Write", {"file_path": "/repo/.claude/settings.json"}
    )
    assert not routes_hooks._guarded_claude_config_edit("Write", {"file_path": "/repo/src/app.py"})
    assert routes_hooks._CLAUDE_CONFIG_EDIT_CARD_TIMEOUT_S == 600.0


def test_the_kill_switch_restores_the_usual_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch restores the usual wait for config edits."""
    monkeypatch.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")
    assert not routes_hooks._guarded_claude_config_edit(
        "Write", {"file_path": "/repo/.claude/settings.json"}
    )


_CARD_A = "elicit_claude_" + "a" * 32
_CARD_B = "elicit_claude_" + "b" * 32
_CARD_C = "elicit_claude_" + "c" * 32


def _fake_clock(monkeypatch: pytest.MonkeyPatch, start: float) -> list[float]:
    """Give the deadline cache an empty store and a settable monotonic clock."""
    monkeypatch.setattr(routes_hooks, "_config_edit_card_deadlines", {})
    clock = [start]
    monkeypatch.setattr(routes_hooks, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    return clock


def test_a_config_edit_deadline_starts_on_the_first_park(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries share the initial deadline; other prompts get their own."""
    clock = _fake_clock(monkeypatch, 1000.0)
    first = routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)
    assert first == 1600.0

    clock[0] = 1336.0  # the hook re-POSTs after its 330 s held poll
    assert routes_hooks._config_edit_card_deadline("conv_a", _CARD_A) == first
    assert routes_hooks._config_edit_card_deadline("conv_a", _CARD_B) == 1936.0
    # Without an id there is nothing to re-attach by, so the POST gets the whole timeout.
    assert routes_hooks._config_edit_card_deadline("conv_a", None) == 1936.0
    assert routes_hooks._config_edit_card_deadlines == {
        "conv_a": {_CARD_A: 1600.0, _CARD_B: 1936.0}
    }


def test_config_edit_deadlines_of_abandoned_prompts_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline older than the hook's day-long retry budget has no caller left and is dropped."""
    clock = _fake_clock(monkeypatch, 1000.0)
    routes_hooks._config_edit_card_deadline("conv_b", _CARD_A)
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)

    clock[0] = 1600.0 + 86400.0 + 1.0
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_B)
    assert routes_hooks._config_edit_card_deadlines["conv_a"] == {_CARD_B: clock[0] + 600.0}
    # A new session's insert also drops a session whose newest deadline is stale.
    routes_hooks._config_edit_card_deadline("conv_c", _CARD_A)
    assert list(routes_hooks._config_edit_card_deadlines) == ["conv_a", "conv_c"]


def test_an_expired_config_edit_deadline_is_kept_until_the_hook_budget_lapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card past its 10-minute deadline is retained, never reset.

    Its hook can still re-POST within its day-long budget; evicting on the
    10-minute expiry alone would hand that retry a fresh window.
    """
    clock = _fake_clock(monkeypatch, 1000.0)
    parked = routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)
    assert parked == 1600.0

    clock[0] = 1600.0 + 60.0  # past the card's deadline, inside the hook's retry budget
    assert routes_hooks._config_edit_card_deadline("conv_a", _CARD_A) == parked
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_B)
    assert routes_hooks._config_edit_card_deadlines["conv_a"][_CARD_A] == parked


def test_cap_pressure_denies_a_new_config_edit_card_without_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a session's retained-deadline cap its new card denies at once and nothing is evicted.

    Evicting a live card would restart its clock when its hook re-POSTs; a
    capped card failing closed is the safe direction.
    """
    clock = _fake_clock(monkeypatch, 1000.0)
    monkeypatch.setattr(routes_hooks, "_MAX_CONFIG_EDIT_CARD_DEADLINES", 2)
    first = routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_B)

    clock[0] = 1001.0
    assert routes_hooks._config_edit_card_deadline("conv_a", _CARD_C) == 1001.0
    assert routes_hooks._config_edit_card_deadlines["conv_a"] == {_CARD_A: first, _CARD_B: 1600.0}


def test_one_sessions_abandoned_cards_leave_another_session_a_live_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Filling one session's capacity never makes another session's card start expired."""
    clock = _fake_clock(monkeypatch, 1000.0)
    monkeypatch.setattr(routes_hooks, "_MAX_CONFIG_EDIT_CARD_DEADLINES", 2)
    for index in range(5):
        routes_hooks._config_edit_card_deadline("conv_a", f"elicit_claude_{index:032x}")
    assert routes_hooks._config_edit_card_deadline("conv_a", _CARD_C) == 1000.0

    clock[0] = 1010.0
    assert routes_hooks._config_edit_card_deadline("conv_b", _CARD_A) == 1610.0


def test_at_the_session_cap_a_new_session_gets_an_unretained_live_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the workspace retains the most sessions, a new session still gets a live card."""
    _fake_clock(monkeypatch, 1000.0)
    monkeypatch.setattr(routes_hooks, "_MAX_CONFIG_EDIT_DEADLINE_SESSIONS", 2)
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)
    routes_hooks._config_edit_card_deadline("conv_b", _CARD_A)

    assert routes_hooks._config_edit_card_deadline("conv_c", _CARD_A) == 1600.0
    assert list(routes_hooks._config_edit_card_deadlines) == ["conv_a", "conv_b"]


def test_an_answered_card_releases_its_sessions_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forgetting the last card of a session removes the session's entry too."""
    _fake_clock(monkeypatch, 1000.0)
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_A)
    routes_hooks._config_edit_card_deadline("conv_a", _CARD_B)
    routes_hooks._forget_config_edit_card_deadline("conv_a", _CARD_A)
    assert routes_hooks._config_edit_card_deadlines == {"conv_a": {_CARD_B: 1600.0}}
    routes_hooks._forget_config_edit_card_deadline("conv_a", _CARD_B)
    assert routes_hooks._config_edit_card_deadlines == {}
