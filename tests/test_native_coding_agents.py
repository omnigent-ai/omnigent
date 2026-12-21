"""Native coding-agent harness lookups, including reversed-alias folding."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent._wrapper_labels import (
    KIRO_NATIVE_WRAPPER_VALUE,
    PI_NATIVE_WRAPPER_VALUE,
    UI_MODE_LABEL_KEY,
    UI_MODE_TERMINAL_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.harness_plugins import KIRO_NATIVE_CODING_AGENT, PI_NATIVE_CODING_AGENT
from omnigent.native.native_coding_agents import (
    CLAUDE_NATIVE_AGENT_NAME,
    declares_user_shells,
    native_coding_agent_for_harness,
    native_coding_agent_for_wrapper_label,
    native_shell_terminal_spec,
    native_shell_terminal_specs,
    public_agent_name,
)


def test_native_pi_alias_resolves_like_canonical() -> None:
    """``native-pi`` resolves to the same native agent as ``pi-native``.

    ``AgentSpec.harness_kind`` returns the raw ``executor.config.harness``, so
    an agent authored as ``native-pi`` must still resolve — else fork/switch
    would drop its terminal-first presentation labels. ``canonicalize_harness``
    folds the alias before the lookup.
    """
    agent = native_coding_agent_for_harness("native-pi")
    assert agent is PI_NATIVE_CODING_AGENT
    assert agent is native_coding_agent_for_harness("pi-native")
    assert agent.presentation_labels == {
        UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE,
        WRAPPER_LABEL_KEY: PI_NATIVE_WRAPPER_VALUE,
    }


def test_canonical_native_harnesses_resolve() -> None:
    """The canonical native spellings all resolve to their agents."""
    for harness in (
        "claude-native",
        "codex-native",
        "pi-native",
        "cursor-native",
        "kimi-native",
        "kiro-native",
    ):
        assert native_coding_agent_for_harness(harness) is not None


def test_native_kimi_alias_resolves_like_canonical() -> None:
    """``native-kimi`` resolves to the same native agent as ``kimi-native``.

    Mirrors the ``native-pi`` fold: ``canonicalize_harness`` maps the reversed
    spelling to the canonical id so a forked/switched kimi-native agent keeps
    its terminal-first presentation labels.
    """
    agent = native_coding_agent_for_harness("native-kimi")
    assert agent is not None
    assert agent is native_coding_agent_for_harness("kimi-native")
    assert agent.terminal_name == "kimi"


def test_kiro_native_agent_metadata_and_aliases() -> None:
    """Kiro has a canonical native identity and reversed alias."""
    assert KIRO_NATIVE_CODING_AGENT.key == "kiro"
    assert KIRO_NATIVE_CODING_AGENT.display_name == "Kiro"
    assert KIRO_NATIVE_CODING_AGENT.agent_name == "kiro-native-ui"
    assert KIRO_NATIVE_CODING_AGENT.harness == "kiro-native"
    assert KIRO_NATIVE_CODING_AGENT.wrapper_label == KIRO_NATIVE_WRAPPER_VALUE
    assert KIRO_NATIVE_CODING_AGENT.terminal_name == "kiro"
    assert native_coding_agent_for_harness("native-kiro") is KIRO_NATIVE_CODING_AGENT
    assert native_coding_agent_for_harness("kiro-native") is KIRO_NATIVE_CODING_AGENT
    assert (
        native_coding_agent_for_wrapper_label(KIRO_NATIVE_WRAPPER_VALUE)
        is KIRO_NATIVE_CODING_AGENT
    )


def test_unknown_harness_returns_none() -> None:
    """A non-native harness stays unresolved (no terminal presentation)."""
    assert native_coding_agent_for_harness("claude-sdk") is None
    assert native_coding_agent_for_harness(None) is None


def test_public_agent_name_hides_native_ui_wrapper_names() -> None:
    """Native-UI wrapper agent names map to their clean public display name.

    The raw ``<tool>-native-ui`` name is an internal implementation detail; a
    session describing itself (``sys_session_get_info``) must surface the
    display name (e.g. ``Pi``) so the model never repeats ``pi-native-ui`` to
    the user.
    """
    assert public_agent_name("pi-native-ui") == "Pi"
    assert public_agent_name("claude-native-ui") == "Claude"
    assert public_agent_name("codex-native-ui") == "Codex"
    assert public_agent_name("cursor-native-ui") == "Cursor"


def test_public_agent_name_passes_through_regular_names() -> None:
    """Non-wrapper names (and ``None``) are returned unchanged.

    Regular Omnigent agents have user-meaningful names that are safe to expose,
    so only the native-UI wrappers are rewritten.
    """
    assert public_agent_name("researcher") == "researcher"
    assert public_agent_name("nessie") == "nessie"
    assert public_agent_name("") == ""
    assert public_agent_name(None) is None


@pytest.mark.posix_only
def test_native_shell_terminal_spec_offers_installed_shells_default_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One terminal per installed shell, keyed by name, ``$SHELL`` first.

    Every native wrapper declares this so "+ New shell" opens the user's login
    shell by default while still offering the other installed shells. Each entry
    is keyed and commanded by its basename and is an unsandboxed caller-process
    shell with cwd override allowed.
    """
    monkeypatch.setattr(
        "omnigent.native.native_coding_agents.installed_interactive_shells",
        lambda: ["fish", "bash", "zsh"],
    )
    spec = native_shell_terminal_spec()
    assert list(spec) == ["fish", "bash", "zsh"]
    for name, entry in spec.items():
        assert entry["command"] == name
        assert entry["allow_cwd_override"] is True
        assert entry["os_env"] == {
            "type": "caller_process",
            "cwd": ".",
            "sandbox": {"type": "none"},
        }


def test_native_shell_terminal_spec_falls_back_to_bash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The materialized spec retains discovery's non-empty bash fallback."""
    monkeypatch.setattr(
        "omnigent.native.native_coding_agents.installed_interactive_shells",
        lambda: ["bash"],
    )
    spec = native_shell_terminal_spec()
    assert list(spec) == ["bash"]
    assert spec["bash"]["command"] == "bash"


def test_native_shell_terminal_specs_builds_runtime_specs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner can replace the fallback with parsed host terminal specs."""
    monkeypatch.setenv("SHELL", "zsh")
    monkeypatch.setattr("shutil.which", lambda shell: f"/resolved/{shell}")
    spec = native_shell_terminal_specs(["zsh", "bash"])
    assert list(spec) == ["zsh", "bash"]
    assert spec["zsh"].command == "/resolved/zsh"
    assert spec["zsh"].allow_cwd_override is True
    assert spec["zsh"].os_env != "inherit"
    assert spec["zsh"].os_env is not None
    assert spec["zsh"].os_env.cwd == "."
    assert spec["zsh"].os_env.sandbox is not None
    assert spec["zsh"].os_env.sandbox.type == "none"


@pytest.mark.posix_only
@pytest.mark.parametrize("source", ["environment", "account"])
def test_native_shell_terminal_specs_preserves_login_shell_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
) -> None:
    """A single lookup suffices to launch the login shell outside PATH."""
    fish = tmp_path / "nix-profile" / "bin" / "fish"
    fish.parent.mkdir(parents=True)
    fish.write_text("#!/bin/sh\n")
    fish.chmod(0o755)
    getpwuid = Mock()
    getpwuid.return_value.pw_shell = str(fish)
    monkeypatch.setattr("pwd.getpwuid", getpwuid)
    if source == "environment":
        monkeypatch.setenv("SHELL", str(fish))
    else:
        monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("omnigent._platform._INTERACTIVE_SHELL_DIRS", ())

    spec = native_shell_terminal_specs(["fish", "bash"])

    assert spec["fish"].command == str(fish)
    assert spec["bash"].command == "bash"
    assert getpwuid.call_count == (1 if source == "account" else 0)


@pytest.mark.parametrize(
    ("name", "harness", "expected"),
    [
        (CLAUDE_NATIVE_AGENT_NAME, "claude-native", True),
        ("grok", "grok", True),
        ("devin", "acp:devin", True),
        ("researcher", "grok", False),
        ("researcher", "acp:devin", False),
        ("researcher", "claude-sdk", False),
        ("", "acp:", False),
    ],
)
def test_declares_user_shells_matches_native_and_acp_picker_specs(
    name: str, harness: str, expected: bool
) -> None:
    """Only specs carrying the generated shell block take the host's shells."""
    from types import SimpleNamespace

    spec = SimpleNamespace(name=name, executor=SimpleNamespace(harness_kind=harness))
    assert declares_user_shells(spec) is expected
    assert declares_user_shells(None) is False
