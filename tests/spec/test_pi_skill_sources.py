"""Tests for Pi host skill discovery (unit transport/filtering + real Pi resource probe)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.host.skill_content import read_skill_content
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.spec.skill_sources import (
    SkillSourceContext,
    resolve_harness_skills,
    resolve_session_skills,
    skill_source_context_from_env,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec, LLMConfig, SkillSpec

_PI_AVAILABLE = (
    shutil.which(os.environ.get("OMNIGENT_PI_PATH", "pi")) is not None
    and shutil.which("node") is not None
)


def _write_pi_skill(
    path: Path,
    *,
    name: str | None = None,
    description: str = "skill description",
    body: str = "Skill instructions body.",
    user_invocable: bool | None = None,
) -> Path:
    """Write a Pi skill file (either ``SKILL.md`` inside a dir or a direct ``.md`` file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if name is not None:
        lines.append(f"name: {name}")
    lines.append(f"description: {description}")
    if user_invocable is not None:
        lines.append(f"user-invocable: {str(user_invocable).lower()}")
    lines.append("---")
    lines.append(body)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_fake_pi_install(root: Path, *, bundled: bool = True) -> Path:
    """Create a minimal fake Pi CLI layout under *root* and return the CLI path."""
    dist = root / "dist"
    cli = dist / "bundle" / "cli.js" if bundled else dist / "cli.js"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("// cli\n", encoding="utf-8")
    core = dist / "core"
    core.mkdir(parents=True, exist_ok=True)
    for filename in ("settings-manager.js", "package-manager.js", "skills.js"):
        (core / filename).write_text("// module\n", encoding="utf-8")
    return cli


def _ctx(
    workspace: Path,
    home: Path,
    *,
    skills_filter: str | list[str] = "all",
    pi_agent_dir: Path | None = None,
    warnings: list[str] | None = None,
) -> SkillSourceContext:
    return SkillSourceContext(
        roots=(workspace,),
        home=home,
        skills_filter=skills_filter,
        bundle_dir=None,
        pi_agent_dir=pi_agent_dir,
        warnings=warnings,
    )


@pytest.mark.parametrize("bundled", [True, False], ids=["bundled-cli", "flat-dist-cli"])
@pytest.mark.parametrize("harness", ["pi", "pi-native", "native-pi"])
def test_pi_discovery_parses_helper_payload_preserves_order_and_sets_offline_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bundled: bool,
    harness: str,
) -> None:
    """Provider returns ``skill:<name>`` specs in Pi order with PI_OFFLINE=1 and HOME pinned."""
    from omnigent.spec import pi_skill_sources

    cli = _make_fake_pi_install(tmp_path / "pi-pkg", bundled=bundled)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    agent_dir = home / ".pi" / "agent"
    agent_dir.mkdir(parents=True)

    dir_skill = workspace / ".pi" / "skills" / "dir-folder" / "SKILL.md"
    flat_a = agent_dir / "skills" / "alpha.md"
    flat_b = agent_dir / "skills" / "beta.md"

    payload = {
        "skills": [
            {
                "name": "frontmatter-review",
                "description": "Review project diffs",
                "filePath": str(dir_skill),
                "baseDir": str(dir_skill.parent),
                "content": "Review body",
            },
            {
                "name": "alpha",
                "description": "Direct markdown alpha",
                "filePath": str(flat_a),
                "baseDir": str(flat_a.parent),
                "content": "Alpha body",
            },
            {
                "name": "beta",
                "description": "Direct markdown beta",
                "filePath": str(flat_b),
                "baseDir": str(flat_b.parent),
                "content": "Beta body",
            },
        ]
    }
    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        captured["cmd"] = cmd
        captured["input"] = json.loads(str(kwargs["input"]))
        captured["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
    monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")
    monkeypatch.setattr(pi_skill_sources.subprocess, "run", fake_run)

    warnings: list[str] = []
    skills = resolve_harness_skills(_ctx(workspace, home, warnings=warnings), harness)

    assert warnings == []
    assert [s.name for s in skills] == [
        "skill:frontmatter-review",
        "skill:alpha",
        "skill:beta",
    ]
    assert skills[0].description == "Review project diffs"
    assert skills[0].content == "Review body"
    assert skills[0].skill_dir == dir_skill.parent
    # Direct .md skills share a baseDir and do not have a SKILL.md directory.
    assert skills[1].skill_dir is None
    assert skills[2].skill_dir is None
    assert skills[1].content == "Alpha body"
    assert skills[2].content == "Beta body"

    request = captured["input"]
    assert isinstance(request, dict)
    assert request["cwd"] == str(workspace)
    assert request["agentDir"] == str(agent_dir)
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["PI_OFFLINE"] == "1"
    assert env["HOME"] == str(home)


@pytest.mark.parametrize("skills_filter", ["none", ["alpha"], ["skill:alpha"], []])
@pytest.mark.parametrize("harness", ["pi", "pi-native", "native-pi"])
def test_pi_discovery_suppresses_host_skills_for_none_and_named_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_filter: str | list[str],
    harness: str,
) -> None:
    """``none`` and named-list filters never invoke Pi host discovery or surface host skills."""
    from omnigent.spec import pi_skill_sources

    called = False

    def fail_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must not be called when host skills are suppressed")

    monkeypatch.setattr(pi_skill_sources.subprocess, "run", fail_run)
    warnings: list[str] = []
    out = resolve_harness_skills(
        _ctx(tmp_path, tmp_path, skills_filter=skills_filter, warnings=warnings), harness
    )
    assert out == []
    assert warnings == []
    assert not called


@pytest.mark.parametrize(
    "failure_mode,expected_fragment",
    [
        ("missing-pi", "Pi CLI"),
        ("missing-node", "Node"),
        ("unsupported-layout", "does not expose"),
        ("nonzero-exit", "exited 2"),
        ("timeout", "timed out"),
        ("invalid-json", "unreadable"),
        ("invalid-schema", "unreadable"),
        ("decode-error", "unreadable"),
    ],
)
def test_pi_discovery_errors_emit_warnings_without_leaking_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_mode: str,
    expected_fragment: str,
) -> None:
    """Unavailable Pi discovery records a sanitized user warning and returns ``[]``."""
    from omnigent.spec import pi_skill_sources

    workspace = tmp_path / "ws"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    secret_marker = "private-local-config-secret-token"

    if failure_mode == "missing-pi":
        monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: None)
        monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")
    elif failure_mode == "missing-node":
        cli = _make_fake_pi_install(tmp_path / "pi-pkg")
        monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
        monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: None)
    elif failure_mode == "unsupported-layout":
        cli = tmp_path / "pi-pkg" / "bin" / "pi"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
        monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")
    else:
        cli = _make_fake_pi_install(tmp_path / "pi-pkg")
        monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
        monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")

        def fake_run(*_args: object, **kwargs: object) -> SimpleNamespace:
            assert kwargs.get("encoding") == "utf-8"
            if failure_mode == "nonzero-exit":
                return SimpleNamespace(returncode=2, stdout="", stderr=secret_marker)
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired("node", 5, stderr=secret_marker)
            if failure_mode == "decode-error":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            if failure_mode == "invalid-json":
                return SimpleNamespace(returncode=0, stdout=secret_marker, stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps({"skills": "bad"}), stderr="")

        monkeypatch.setattr(pi_skill_sources.subprocess, "run", fake_run)

    warnings: list[str] = []
    with caplog.at_level("WARNING"):
        out = resolve_harness_skills(_ctx(workspace, home, warnings=warnings), "pi-native")

    assert out == []
    assert len(warnings) == 1
    assert expected_fragment in warnings[0]
    assert secret_marker not in warnings[0]
    assert str(tmp_path) not in warnings[0]


def test_pi_discovery_bridges_claude_plugins_without_mutating_user_agent_dir_or_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``pi_claude_plugins`` enabled, RPC Pi discovery composes a temporary agent dir."""
    from omnigent.spec import pi_skill_sources

    cli = _make_fake_pi_install(tmp_path / "pi-pkg")
    home = tmp_path / "home"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pi_agent = home / ".pi" / "agent"
    pi_agent.mkdir(parents=True)
    (pi_agent / "settings.json").write_text(
        json.dumps({"skills": ["./extra-skills"]}), encoding="utf-8"
    )
    claude_dir = home / ".claude"
    plugin_root = claude_dir / "plugins" / "cache" / "market" / "toolkit" / "1.0.0"
    _write_pi_skill(plugin_root / "skills" / "review" / "SKILL.md", name="review")
    (claude_dir / "plugins").mkdir(parents=True, exist_ok=True)
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"toolkit@market": [{"installPath": str(plugin_root)}]}}),
        encoding="utf-8",
    )
    (claude_dir / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"toolkit@market": True}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv(FEATURES_ENV_VAR, "pi_claude_plugins")
    monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
    monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")

    observed: dict[str, object] = {}

    def fake_run(_cmd: list[str], **kwargs: object) -> SimpleNamespace:
        req = json.loads(str(kwargs["input"]))
        temp_agent = Path(req["agentDir"])
        observed["agent_dir"] = temp_agent
        observed["settings"] = json.loads((temp_agent / "settings.json").read_text())
        observed["has_mcp_json"] = (temp_agent / "mcp.json").exists()
        return SimpleNamespace(returncode=0, stdout=json.dumps({"skills": []}), stderr="")

    monkeypatch.setattr(pi_skill_sources.subprocess, "run", fake_run)

    resolve_harness_skills(_ctx(workspace, home, pi_agent_dir=pi_agent), "pi")

    assert observed["agent_dir"] != pi_agent
    assert not Path(observed["agent_dir"]).exists()  # temp dir cleaned up
    assert observed["has_mcp_json"] is False
    settings = observed["settings"]
    assert isinstance(settings, dict)
    assert str((plugin_root / "skills" / "review").resolve()) in settings["skills"]
    # Original user settings.json was never modified.
    assert json.loads((pi_agent / "settings.json").read_text()) == {"skills": ["./extra-skills"]}


def test_pi_native_discovery_does_not_bridge_claude_plugins_into_unmanaged_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native Pi may run unmanaged, so plugin skills it never loads are not advertised."""
    from omnigent.spec import pi_skill_sources

    cli = _make_fake_pi_install(tmp_path / "pi-pkg")
    home = tmp_path / "home"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pi_agent = home / ".pi" / "agent"
    pi_agent.mkdir(parents=True)
    (pi_agent / "settings.json").write_text(
        json.dumps({"skills": ["./extra-skills"]}), encoding="utf-8"
    )
    claude_dir = home / ".claude"
    plugin_root = claude_dir / "plugins" / "cache" / "market" / "toolkit" / "1.0.0"
    _write_pi_skill(plugin_root / "skills" / "review" / "SKILL.md", name="review")
    (claude_dir / "plugins").mkdir(parents=True, exist_ok=True)
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"toolkit@market": [{"installPath": str(plugin_root)}]}}),
        encoding="utf-8",
    )
    (claude_dir / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"toolkit@market": True}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv(FEATURES_ENV_VAR, "pi_claude_plugins")
    monkeypatch.setattr(pi_skill_sources, "resolve_cli_binary", lambda _: str(cli))
    monkeypatch.setattr(pi_skill_sources.shutil, "which", lambda _: "/usr/bin/node")

    observed: dict[str, object] = {}

    def fake_run(_cmd: list[str], **kwargs: object) -> SimpleNamespace:
        req = json.loads(str(kwargs["input"]))
        temp_agent = Path(req["agentDir"])
        observed["agent_dir"] = temp_agent
        observed["settings"] = json.loads((temp_agent / "settings.json").read_text())
        observed["has_mcp_json"] = (temp_agent / "mcp.json").exists()
        return SimpleNamespace(returncode=0, stdout=json.dumps({"skills": []}), stderr="")

    monkeypatch.setattr(pi_skill_sources.subprocess, "run", fake_run)

    resolve_harness_skills(_ctx(workspace, home, pi_agent_dir=pi_agent), "pi-native")

    assert observed["agent_dir"] == pi_agent
    assert observed["settings"] == {"skills": ["./extra-skills"]}
    assert not (pi_agent / "mcp.json").exists()


@pytest.mark.skipif(not _PI_AVAILABLE, reason="requires installed Pi CLI and Node")
def test_real_pi_resource_probe_discovers_sources_precedence_exclusions_and_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Own-process Pi probe verifies authoritative discovery without inference or installs."""
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    agent_dir = home / ".pi" / "agent"
    workspace.mkdir(parents=True)
    agent_dir.mkdir(parents=True)

    # 1. Project configured skill path (highest precedence: rank 0).
    proj_cfg_dir = workspace / "custom-project-skills"
    _write_pi_skill(
        proj_cfg_dir / "shared-skill" / "SKILL.md",
        name="shared-skill",
        description="from project settings",
        body="Project settings winner.",
    )
    # 2. Project auto-discovered .pi/skills (rank 1) with direct .md and frontmatter override.
    _write_pi_skill(
        workspace / ".pi" / "skills" / "folder-mismatch" / "SKILL.md",
        name="renamed-project-skill",
        description="uses frontmatter name",
        body="Renamed body.",
    )
    _write_pi_skill(
        workspace / ".pi" / "skills" / "direct-a.md",
        name="direct-alpha",
        description="first direct md skill",
        body="Direct alpha body.",
    )
    _write_pi_skill(
        workspace / ".pi" / "skills" / "direct-b.md",
        name="direct-beta",
        description="second direct md skill",
        body="Direct beta body.",
    )
    _write_pi_skill(
        workspace / ".pi" / "skills" / "excluded-skill" / "SKILL.md",
        name="excluded-skill",
        description="should be excluded by - pattern",
    )
    _write_pi_skill(
        workspace / ".pi" / "skills" / "hidden-skill" / "SKILL.md",
        name="hidden-skill",
        description="internal skill hidden from slash menu",
        user_invocable=False,
    )
    # 3. Project .agents/skills (rank 1 auto).
    _write_pi_skill(
        workspace / ".agents" / "skills" / "portable-project" / "SKILL.md",
        name="portable-project",
        description="from workspace .agents/skills",
    )
    # 4. Global configured skill path (rank 2) + colliding name that must lose to project.
    global_cfg_dir = home / "extra-global-skills"
    _write_pi_skill(
        global_cfg_dir / "shared-skill" / "SKILL.md",
        name="shared-skill",
        description="from global settings (should lose)",
    )
    _write_pi_skill(
        global_cfg_dir / "global-configured" / "SKILL.md",
        name="global-configured",
        description="from global settings",
    )
    # 5. Global auto-discovered ~/.pi/agent/skills and ~/.agents/skills (rank 3).
    _write_pi_skill(
        agent_dir / "skills" / "global-auto" / "SKILL.md",
        name="global-auto",
        description="from global agent skills",
        body="Global auto instructions.",
    )
    _write_pi_skill(
        home / ".agents" / "skills" / "global-portable" / "SKILL.md",
        name="global-portable",
        description="from home .agents/skills",
    )
    # 6. Local Pi package (rank 4) + uninstalled remote npm package that must be skipped offline.
    local_pkg = tmp_path / "local-pi-pkg"
    (local_pkg / "package.json").parent.mkdir(parents=True)
    (local_pkg / "package.json").write_text(
        json.dumps({"name": "fixture-pi-pkg", "pi": {"skills": ["./pkg-skills"]}}),
        encoding="utf-8",
    )
    _write_pi_skill(
        local_pkg / "pkg-skills" / "pkg-skill" / "SKILL.md",
        name="pkg-skill",
        description="from local pi package",
    )
    _write_pi_skill(
        local_pkg / "pkg-skills" / "shared-skill" / "SKILL.md",
        name="shared-skill",
        description="from package (should lose)",
    )

    (workspace / ".pi").mkdir(parents=True, exist_ok=True)
    (workspace / ".pi" / "settings.json").write_text(
        json.dumps(
            {
                "skills": [
                    str(proj_cfg_dir),
                    "-skills/excluded-skill",
                ],
                "packages": [str(local_pkg)],
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "settings.json").write_text(
        json.dumps(
            {
                "skills": [str(global_cfg_dir)],
                # Uninstalled npm package must be skipped offline without network or install.
                "packages": ["npm:@nonexistent-example/never-install-me@0.0.1"],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)

    warnings: list[str] = []
    ctx = skill_source_context_from_env(
        roots=(workspace,),
        harness="pi-native",
        warnings=warnings,
    )
    skills = resolve_harness_skills(ctx, "pi-native")
    assert warnings == []

    by_name = {s.name: s for s in skills}
    names = [s.name for s in skills]
    expected_present = {
        "skill:shared-skill",
        "skill:renamed-project-skill",
        "skill:direct-alpha",
        "skill:direct-beta",
        "skill:portable-project",
        "skill:global-configured",
        "skill:global-auto",
        "skill:global-portable",
        "skill:pkg-skill",
    }
    assert set(names) == expected_present
    assert "skill:excluded-skill" not in by_name
    assert "skill:hidden-skill" not in by_name
    assert "skill:folder-mismatch" not in by_name

    # Project settings beat global settings and package on collision.
    assert by_name["skill:shared-skill"].description == "from project settings"
    assert by_name["skill:shared-skill"].content == "Project settings winner."

    # Precedence order: project settings < project auto < global settings < global auto < packages.
    assert names.index("skill:shared-skill") < names.index("skill:renamed-project-skill")
    assert names.index("skill:renamed-project-skill") < names.index("skill:global-configured")
    assert names.index("skill:global-configured") < names.index("skill:global-auto")
    assert names.index("skill:global-auto") < names.index("skill:pkg-skill")

    # No npm install side effects in the isolated agent dir.
    assert not (agent_dir / "npm").exists()

    # Multiple direct .md skills in the same directory survive resolve_session_skills.
    spec = AgentSpec(
        spec_version=1,
        name="pi-agent",
        llm=LLMConfig(model="test"),
        executor=ExecutorSpec(config={"harness": "pi"}),
        skills=[
            SkillSpec(
                name="bundled-skill",
                description="Bundled",
                content="Bundled body",
                skill_dir=tmp_path / "bundle" / "skills" / "bundled-skill",
            )
        ],
    )
    session_skills = resolve_session_skills(spec, (workspace,), None, warnings=warnings)
    session_names = [s.name for s in session_skills]
    assert "bundled-skill" in session_names
    assert "skill:direct-alpha" in session_names
    assert "skill:direct-beta" in session_names

    # read_skill_content resolves global Pi skills with stripped content and no path leakage.
    content = read_skill_content("pi-native", "skill:global-auto")
    assert content == {
        "name": "skill:global-auto",
        "description": "from global agent skills",
        "content": "Global auto instructions.",
        "truncated": False,
    }


@pytest.mark.skipif(not _PI_AVAILABLE, reason="requires installed Pi CLI and Node")
def test_real_pi_resource_probe_reports_invalid_settings_and_unreadable_skills_as_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Broken Pi settings or unreadable skills surface sanitized incomplete-catalog warnings."""
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    agent_dir = home / ".pi" / "agent"
    (workspace / ".pi").mkdir(parents=True)
    agent_dir.mkdir(parents=True)

    _write_pi_skill(
        agent_dir / "skills" / "valid-skill" / "SKILL.md",
        name="valid-skill",
        description="still loads alongside broken project settings",
    )
    (workspace / ".pi" / "settings.json").write_text("{not valid json", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)

    warnings: list[str] = []
    ctx = skill_source_context_from_env(roots=(workspace,), harness="pi-native", warnings=warnings)
    skills = resolve_harness_skills(ctx, "pi-native")

    assert [s.name for s in skills] == ["skill:valid-skill"]
    assert warnings == ["Pi host skills incomplete: Pi project settings could not be read."]
    assert str(tmp_path) not in warnings[0]


@pytest.mark.skipif(not _PI_AVAILABLE, reason="requires installed Pi CLI and Node")
def test_real_pi_resource_probe_honors_relative_pi_coding_agent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative ``PI_CODING_AGENT_DIR`` resolves against the selected workspace."""
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    custom_agent = workspace / "custom-pi-agent"
    home.mkdir()
    _write_pi_skill(
        custom_agent / "skills" / "env-override" / "SKILL.md",
        name="env-override",
        description="from relative PI_CODING_AGENT_DIR",
    )
    _write_pi_skill(
        home / ".pi" / "agent" / "skills" / "default-home" / "SKILL.md",
        name="default-home",
        description="from default home (overridden)",
    )

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "custom-pi-agent")
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)

    warnings: list[str] = []
    ctx = skill_source_context_from_env(roots=(workspace,), harness="pi", warnings=warnings)
    skills = resolve_harness_skills(ctx, "pi")

    assert warnings == []
    assert [s.name for s in skills] == ["skill:env-override"]
