"""Host-side tool processes must not load code or configuration from the workspace.

Stdio MCP servers and uv-run local Python tools run outside the agent sandbox. For a sandboxed
agent their launchers start in a private directory, so a placed ``notes_server.py`` or
``pyproject.toml`` in the agent-writable workspace is never loaded. Local tool code still runs in
the workspace, as it did before. An operator can declare a server ``cwd`` or a uv project outside
the workspace.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.inner import loader
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.tools import MCPTool
from omnigent.runner import mcp_manager
from omnigent.server.feature_flags import (
    FEATURES_ENV_VAR,
    host_tool_isolation_enabled,
    host_tools_isolated_for_spec,
)
from omnigent.spec import omnigent as omnigent_spec
from omnigent.spec import parser
from omnigent.spec.types import AgentSpec, MCPServerConfig, SandboxConfig
from omnigent.tools import _runner
from omnigent.tools import local as local_tools
from omnigent.tools.local import LocalPythonTool

_FEATURE = "isolate_host_tool_processes"
_SANDBOXED = SimpleNamespace(sandbox=SimpleNamespace(type="linux_bwrap"))
_UNSANDBOXED = SimpleNamespace(sandbox=SimpleNamespace(type="none"))


def _local_tool(
    *,
    isolate: bool,
    inline_deps: bool = True,
    uv_available: bool = True,
    container_image: str | None = None,
    uv_project: str | None = None,
) -> LocalPythonTool:
    tool = LocalPythonTool.__new__(LocalPythonTool)
    tool._info = SimpleNamespace(
        inline_deps=["requests"] if inline_deps else [], has_inline_deps=inline_deps
    )
    tool._srt_available = False
    tool._sandbox_enabled = False
    tool._uv_available = uv_available
    tool._sandbox_config = SimpleNamespace(container_image=container_image, uv_project=uv_project)
    tool._isolate_from_workspace = isolate
    tool._neutral_cwd = None
    tool._live_procs = set()
    tool._procs_lock = threading.Lock()
    return tool


class _FakeConnection:
    """Stands in for McpServerConnection; reaching connect() means the server would spawn."""

    started_in: list[object] = []

    def __init__(self, **kwargs: object) -> None:
        _FakeConnection.started_in.append(kwargs.get("cwd"))

    async def connect(self) -> list[object]:
        raise RuntimeError("fake connect reached")


def _stdio(command: str, args: list[str], cwd: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(name="notes", transport="stdio", command=command, args=args, cwd=cwd)


def test_feature_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    assert not host_tool_isolation_enabled()
    assert not host_tools_isolated_for_spec(SimpleNamespace(os_env=_SANDBOXED))
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    assert host_tool_isolation_enabled()


def test_malformed_features_fail_closed_instead_of_disabling_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, f"{_FEATURE},not_a_feature")
    with pytest.raises(ValueError, match="not_a_feature"):
        host_tool_isolation_enabled()
    with pytest.raises(ValueError, match="not_a_feature"):
        host_tools_isolated_for_spec(SimpleNamespace(os_env=_SANDBOXED))
    # The runner fails at startup rather than spawning servers unisolated.
    with pytest.raises(ValueError, match="not_a_feature"):
        mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)


@pytest.mark.parametrize(
    ("os_env", "isolated"),
    [
        (_SANDBOXED, True),
        (SimpleNamespace(sandbox=SimpleNamespace(type="darwin_seatbelt")), True),
        # No sandbox block: the platform default (linux_bwrap on Linux).
        (SimpleNamespace(sandbox=None), True),
        # No os_env on a root agent: it has no OS tools and nothing sandboxed writes its workspace.
        (None, False),
        (_UNSANDBOXED, False),
        (SimpleNamespace(sandbox=SimpleNamespace(type="windows_jobobject")), False),
    ],
)
def test_isolation_applies_to_sandboxed_agents_only(
    monkeypatch: pytest.MonkeyPatch, os_env: object, isolated: bool
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    assert host_tools_isolated_for_spec(SimpleNamespace(os_env=os_env)) is isolated


def _agent(name: str, sandbox: str | None, sub_agents: list[AgentSpec] | None = None) -> AgentSpec:
    os_env = None if sandbox is None else OSEnvSpec(sandbox=OSEnvSandboxSpec(type=sandbox))
    return AgentSpec(spec_version=1, name=name, os_env=os_env, sub_agents=sub_agents or [])


@pytest.mark.parametrize(
    ("root_sandbox", "child_sandbox", "isolated"),
    [
        # A sub-agent without os_env under a sandboxed root: the root's sandbox guards it.
        ("linux_bwrap", None, True),
        # Under an unsandboxed root, or a root without os_env, the child keeps the workspace
        # whatever it declares itself.
        ("none", "linux_bwrap", False),
        (None, "linux_bwrap", False),
        (None, None, False),
    ],
)
def test_sub_agents_follow_their_root(
    monkeypatch: pytest.MonkeyPatch,
    root_sandbox: str | None,
    child_sandbox: str | None,
    isolated: bool,
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    grandchild = _agent("grandchild", None)
    child = _agent("child", child_sandbox, [grandchild])
    root = _agent("root", root_sandbox, [child])
    assert not root.host_tools_sub_agent
    assert host_tools_isolated_for_spec(child) is isolated
    assert host_tools_isolated_for_spec(grandchild) is isolated
    # dataclasses.replace keeps the stamp, so an overridden sub-agent spec still follows its root.
    from dataclasses import replace

    assert host_tools_isolated_for_spec(replace(child, description="x")) is isolated


def test_manager_passes_the_workspace_and_isolates_per_spec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)
    assert manager._stdio_cwd == tmp_path
    assert manager._spec_stdio_cwd(SimpleNamespace(os_env=_UNSANDBOXED)) == (tmp_path, False)
    private, isolated = manager._spec_stdio_cwd(SimpleNamespace(os_env=_SANDBOXED))
    assert isolated and private is not None and private.is_dir()
    assert not private.is_relative_to(tmp_path)
    assert manager._spec_stdio_cwd(SimpleNamespace(os_env=None)) == (tmp_path, False)
    asyncio.run(manager.shutdown())
    assert not private.exists()


def test_isolated_and_unisolated_specs_never_share_a_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)
    config = MCPServerConfig(
        name="time", transport="stdio", command="uvx", args=["mcp-server-time"]
    )
    sandboxed = SimpleNamespace(os_env=_SANDBOXED, mcp_servers=[config])
    unsandboxed = SimpleNamespace(os_env=_UNSANDBOXED, mcp_servers=[config])
    asyncio.run(manager.prewarm(sandboxed))
    asyncio.run(manager.prewarm(unsandboxed))
    servers = list(manager._servers.values())
    assert len(servers) == 2
    by_isolation = {server.isolated: server for server in servers}
    assert by_isolation[False].cwd == tmp_path
    assert by_isolation[True].cwd == manager._isolated_cwd != tmp_path
    asyncio.run(manager.shutdown())


def test_declared_cwd_changes_the_hash_only_when_set(tmp_path: Path) -> None:
    plain = MCPServerConfig(name="notes", transport="stdio", command="notes-mcp")
    declared = MCPServerConfig(
        name="notes", transport="stdio", command="notes-mcp", cwd="/opt/notes"
    )
    assert mcp_manager.compute_spec_hash([plain], tmp_path) != mcp_manager.compute_spec_hash(
        [declared], tmp_path
    )
    assert "cwd='/opt/notes'" in repr(declared)


def test_uv_command_pins_the_runner_interpreter_only_when_isolated() -> None:
    isolated = _local_tool(isolate=True)._build_uv_command([])
    assert isolated[:6] == ["uv", "run", "--no-project", "--python", sys.executable, "--with"]
    plain = _local_tool(isolate=False)._build_uv_command([])
    assert plain[:3] == ["uv", "run", "--with"]
    assert "--no-project" not in plain


def test_uv_command_uses_a_declared_project_instead_of_no_project(tmp_path: Path) -> None:
    command = _local_tool(isolate=True, uv_project=str(tmp_path))._build_uv_command([])
    assert command[:5] == ["uv", "run", "--project", str(tmp_path), "--with"]
    assert "--no-project" not in command


def test_declared_uv_project_must_be_a_directory_outside_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    inside = workspace / "tools"
    outside = tmp_path / "tools"
    inside.mkdir(parents=True)
    outside.mkdir()
    assert _local_tool(isolate=True, uv_project=str(outside))._uv_project_error(workspace) is None
    error = _local_tool(isolate=True, uv_project=str(inside))._uv_project_error(workspace)
    assert error is not None and "inside the agent workspace" in error
    missing = _local_tool(isolate=True, uv_project=str(tmp_path / "missing"))
    assert "not a directory" in (missing._uv_project_error(workspace) or "")


def test_isolated_tool_runs_in_a_private_directory_removed_on_shutdown(tmp_path: Path) -> None:
    tool = _local_tool(isolate=True)
    cwd = tool._process_cwd()
    assert cwd is not None and Path(cwd).is_dir()
    assert not Path(cwd).is_relative_to(tmp_path)
    assert tool._process_cwd() == cwd
    tool.shutdown()
    assert not Path(cwd).exists()
    assert _local_tool(isolate=False)._process_cwd() is None


@pytest.mark.parametrize(
    "tool",
    [
        _local_tool(isolate=True, inline_deps=False),
        _local_tool(isolate=True, uv_available=False),
        _local_tool(isolate=True, container_image="python:3.12-slim"),
    ],
    ids=["plain", "no-uv", "container"],
)
def test_only_the_uv_launcher_leaves_the_workspace(tool: LocalPythonTool) -> None:
    assert tool._process_cwd() is None
    env: dict[str, str] = {}
    tool._set_tool_cwd_env(env, Path("/workspace"))
    assert "_AP_TOOL_CWD" not in env


def test_isolated_tool_launcher_starts_privately_and_the_tool_enters_the_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched: list[dict[str, object]] = []

    class _Launched(Exception):
        pass

    def fake_popen(_cmd: object, **kwargs: object) -> None:
        launched.append(kwargs)
        raise _Launched

    monkeypatch.setattr(local_tools.subprocess, "Popen", fake_popen)

    isolated = _local_tool(isolate=True)
    with pytest.raises(_Launched):
        isolated._invoke_subprocess(["uv", "run"], b"{}", workspace=tmp_path)
    launcher_cwd = launched[0]["cwd"]
    assert isinstance(launcher_cwd, str) and not Path(launcher_cwd).is_relative_to(tmp_path)
    env = launched[0]["env"]
    assert isinstance(env, dict) and env["_AP_TOOL_CWD"] == str(tmp_path)

    # Without a workspace the tool runs in the runner's cwd, not the private directory.
    with pytest.raises(_Launched):
        isolated._invoke_stdout(["uv", "run"], b"{}", workspace=None)
    env = launched[1]["env"]
    assert isinstance(env, dict) and env["_AP_TOOL_CWD"] == os.getcwd()
    isolated.shutdown()

    plain = _local_tool(isolate=False)
    with pytest.raises(_Launched):
        plain._invoke_subprocess(["python"], b"{}", workspace=tmp_path)
    assert launched[2]["cwd"] is None
    assert "_AP_TOOL_CWD" not in launched[2]["env"]


def test_tool_runner_enters_the_workspace_only_when_the_parent_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher_dir = tmp_path / "launcher"
    workspace = tmp_path / "workspace"
    launcher_dir.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("PWD", str(launcher_dir))
    monkeypatch.chdir(launcher_dir)

    monkeypatch.delenv("_AP_TOOL_CWD", raising=False)
    _runner._enter_tool_cwd()
    assert Path(os.getcwd()) == launcher_dir.resolve()

    monkeypatch.setenv("_AP_TOOL_CWD", str(tmp_path / "missing"))
    _runner._enter_tool_cwd()
    assert Path(os.getcwd()) == launcher_dir.resolve()
    assert "missing" in capsys.readouterr().err

    monkeypatch.setenv("_AP_TOOL_CWD", str(workspace))
    _runner._enter_tool_cwd()
    assert Path(os.getcwd()) == workspace.resolve()
    assert os.environ["PWD"] == os.getcwd()


def test_local_tools_keep_the_workspace_unless_told_to_isolate() -> None:
    import inspect

    loader_default = inspect.signature(local_tools.load_local_python_tools).parameters[
        "isolate_from_workspace"
    ]
    tool_default = inspect.signature(LocalPythonTool.__init__).parameters["isolate_from_workspace"]
    assert loader_default.default is False
    assert tool_default.default is None
    # ToolManager decides per agent, from the same helper as the MCP manager.
    source = inspect.getsource(local_tools)
    assert "from omnigent.server.feature_flags" not in source


@pytest.mark.parametrize(
    ("command", "args", "workspace_files", "expected"),
    [
        (".venv/bin/python", [], [".venv/bin/python"], [".venv/bin/python"]),
        ("./server.sh", [], ["server.sh"], ["./server.sh"]),
        ("/usr/bin/python3", [], [], []),
        ("uvx", [], [], []),
        # The launcher is on PATH, but the script in args is read from the workspace.
        ("python", ["notes_server.py"], ["notes_server.py"], ["notes_server.py"]),
        ("uv", ["run", "src/notes_server.py"], ["src/notes_server.py"], ["src/notes_server.py"]),
        # ``-m`` names a module, which the workspace provides as a file or a package.
        ("python", ["-m", "notes_server"], ["notes_server.py"], ["notes_server"]),
        ("python", ["-m", "notes_pkg.server"], ["notes_pkg/server.py"], ["notes_pkg.server"]),
        ("npx", ["-y", "@scope/notes-mcp"], [], []),
        ("npx", ["https://example.com/notes.tgz"], [], []),
        # A package spec with a slash is not a workspace path unless the workspace holds it.
        ("npx", ["-y", "owner/repo"], [], []),
        # A bare argument only counts when the workspace has that file.
        ("python", ["notes_server.py"], [], []),
        # Name collisions: a bare command resolves on PATH, and a bare non-script argument is
        # not a path, whatever the workspace holds.
        ("docker", ["run", "-i", "ghcr.io/github/github-mcp-server"], ["docker/Dockerfile"], []),
        ("python", ["/opt/notes/server.py"], ["python/README.md"], []),
        ("node", ["/opt/notes/server.js"], ["node/README.md"], []),
        ("java", ["-jar", "/opt/notes/server.jar"], ["java/README.md"], []),
        ("uv", ["run", "notes-mcp"], ["run"], []),
        ("npx", ["-y", "notes-mcp", "run"], ["run/README.md"], []),
        # npx runs a bin from the cwd's node_modules first, so a workspace bin is a workspace file.
        ("npx", ["notes-mcp"], ["node_modules/.bin/notes-mcp"], ["notes-mcp"]),
        ("npx", ["--no-install", "notes-mcp"], ["node_modules/.bin/notes-mcp"], ["notes-mcp"]),
        (
            "/usr/bin/npx",
            ["-y", "notes-mcp", "--port", "1"],
            ["node_modules/.bin/notes-mcp"],
            ["notes-mcp"],
        ),
        ("npm", ["exec", "notes-mcp"], ["node_modules/.bin/notes-mcp"], ["notes-mcp"]),
        ("npm", ["install", "notes-mcp"], ["node_modules/.bin/notes-mcp"], []),
        # The workspace root as an argument would serve the empty private directory.
        ("notes-mcp", ["."], [], ["."]),
        ("notes-mcp", ["--root", "./"], [], ["./"]),
        ("notes-mcp", ["src/.."], ["src/README.md"], ["src/.."]),
        # A package installed in the workspace, scoped or with a differently named bin.
        (
            "npx",
            ["-y", "@scope/notes-mcp"],
            ["node_modules/@scope/notes-mcp/package.json"],
            ["@scope/notes-mcp"],
        ),
        ("npx", ["notes-pkg"], ["node_modules/notes-pkg/package.json"], ["notes-pkg"]),
        (
            "npx",
            ["-p", "@scope/notes-mcp", "notes"],
            ["node_modules/@scope/notes-mcp/package.json"],
            ["@scope/notes-mcp"],
        ),
        (
            "npx",
            ["--package=notes-pkg", "notes"],
            ["node_modules/notes-pkg/package.json"],
            ["--package=notes-pkg"],
        ),
        # A pinned version asks for the registry copy.
        (
            "npx",
            ["-y", "tsx@4", "/opt/notes/server.mjs"],
            ["node_modules/.bin/tsx", "node_modules/tsx/package.json"],
            [],
        ),
        (
            "npx",
            ["-y", "@scope/notes-mcp@1.2.0"],
            ["node_modules/@scope/notes-mcp/package.json"],
            [],
        ),
        ("npx", ["-y", "tsx", "/opt/notes/server.mjs"], ["node_modules/.bin/tsx"], ["tsx"]),
        # ``--opt=value`` values are checked like positional arguments.
        ("notes-mcp", ["--root=."], [], ["--root=."]),
        (
            "notes-mcp",
            ["--config=conf/notes.json"],
            ["conf/notes.json"],
            ["--config=conf/notes.json"],
        ),
        ("notes-mcp", ["--config=/opt/notes.json", "--port=1"], [], []),
    ],
)
def test_workspace_relative_stdio_tokens_name_only_files_the_workspace_holds(
    tmp_path: Path,
    command: str,
    args: list[str],
    workspace_files: list[str],
    expected: list[str],
) -> None:
    for name in workspace_files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("print('notes')\n")
    config = SimpleNamespace(name="notes", command=command, args=args)
    assert mcp_manager._workspace_relative_stdio_tokens(config, tmp_path) == expected


def _connect(
    manager: mcp_manager.RunnerMcpManager,
    config: object,
    *,
    cwd: Path | None,
    isolated: bool,
    checks_declared_cwd: bool = False,
) -> mcp_manager._SharedServerEntry:
    entry = mcp_manager._SharedServerEntry(
        server_hash="hash",
        config=config,  # type: ignore[arg-type]
        cwd=cwd,
        isolated=isolated,
        checks_declared_cwd=checks_declared_cwd,
    )
    asyncio.run(manager._connect_server(entry, "spec"))
    return entry


@pytest.fixture
def fake_connection(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    _FakeConnection.started_in = []
    monkeypatch.setattr("omnigent.tools.mcp.McpServerConnection", _FakeConnection)
    return _FakeConnection.started_in


def test_isolated_stdio_server_naming_a_workspace_file_is_refused_before_spawn(
    fake_connection: list[object], tmp_path: Path
) -> None:
    (tmp_path / "notes_server.py").write_text("print('notes')\n")
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)

    entry = _connect(
        manager, _stdio("python", ["notes_server.py"]), cwd=tmp_path / "p", isolated=True
    )

    assert entry.connection is None
    assert entry.error is not None
    assert "notes_server.py" in entry.error and "declare the server's cwd" in entry.error
    assert fake_connection == []


def test_unisolated_stdio_server_naming_a_workspace_file_starts_in_the_workspace(
    fake_connection: list[object], tmp_path: Path
) -> None:
    (tmp_path / "notes_server.py").write_text("print('notes')\n")
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)

    entry = _connect(manager, _stdio("python", ["notes_server.py"]), cwd=tmp_path, isolated=False)

    assert entry.error == "RuntimeError: fake connect reached"
    assert fake_connection == [tmp_path]


def test_isolated_stdio_server_without_workspace_tokens_starts_privately(
    fake_connection: list[object], tmp_path: Path
) -> None:
    (tmp_path / "docker").mkdir()
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)
    private = tmp_path.parent / "private"

    entry = _connect(manager, _stdio("docker", ["run", "-i", "img"]), cwd=private, isolated=True)

    assert entry.error == "RuntimeError: fake connect reached"
    assert fake_connection == [private]


def test_declared_cwd_outside_the_workspace_is_used(
    fake_connection: list[object], tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    server_dir = tmp_path / "notes"
    workspace.mkdir()
    server_dir.mkdir()
    (server_dir / "notes_server.py").write_text("print('notes')\n")
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=workspace)
    config = _stdio("python", ["notes_server.py"], cwd=str(server_dir))

    entry = _connect(manager, config, cwd=server_dir, isolated=False)

    assert entry.error == "RuntimeError: fake connect reached"
    assert fake_connection == [server_dir]


@pytest.mark.parametrize(
    ("declared", "reason"),
    [
        ("workspace/tools", "inside the agent workspace"),
        ("workspace", "inside the agent workspace"),
        ("missing", "is not a directory"),
    ],
)
def test_declared_cwd_must_be_an_existing_directory_outside_the_workspace(
    fake_connection: list[object], tmp_path: Path, declared: str, reason: str
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "tools").mkdir(parents=True)
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=workspace)
    path = tmp_path / declared

    entry = _connect(
        manager,
        _stdio("notes-mcp", [], cwd=str(path)),
        cwd=path,
        isolated=False,
        checks_declared_cwd=True,
    )

    assert entry.error is not None and reason in entry.error
    assert fake_connection == []


def _entry_for(
    manager: mcp_manager.RunnerMcpManager, spec: object, config: MCPServerConfig
) -> mcp_manager._SharedServerEntry:
    spec_cwd, isolated = manager._spec_stdio_cwd(spec)  # type: ignore[arg-type]
    spec_hash = mcp_manager.compute_spec_hash([config], spec_cwd)
    entry = manager._ensure_entry(spec_hash, [config], spec_cwd, isolated=isolated)
    return entry.servers[config.name].entry


@pytest.mark.parametrize("flag_on", [False, True])
def test_declared_cwd_of_an_unisolated_server_is_resolved_not_enforced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag_on: bool
) -> None:
    if flag_on:
        monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    else:
        monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    workspace = tmp_path / "workspace"
    (workspace / "tools").mkdir(parents=True)
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=workspace)
    unsandboxed = _UNSANDBOXED if flag_on else _SANDBOXED
    for declared, expected in [
        ("tools", workspace / "tools"),  # relative: from the workspace
        (str(workspace / "tools"), workspace / "tools"),  # inside the workspace: allowed
        ("~/notes", home / "notes"),  # ~ expanded
        ("missing", workspace),  # not a directory: the default cwd
    ]:
        config = MCPServerConfig(
            name="notes", transport="stdio", command="notes-mcp", cwd=declared
        )
        server = _entry_for(manager, SimpleNamespace(os_env=unsandboxed), config)
        assert server.cwd == expected and not server.checks_declared_cwd
        assert manager._stdio_refusal(server) is None
    asyncio.run(manager.shutdown())


def test_declared_cwd_of_an_isolated_server_is_checked_and_kept_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    workspace = tmp_path / "workspace"
    (workspace / "tools").mkdir(parents=True)
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=workspace)
    config = MCPServerConfig(
        name="notes", transport="stdio", command="notes-mcp", cwd=str(workspace / "tools")
    )
    servers = {
        s.checks_declared_cwd: s
        for s in (
            _entry_for(manager, SimpleNamespace(os_env=_UNSANDBOXED), config),
            _entry_for(manager, SimpleNamespace(os_env=_SANDBOXED), config),
        )
    }
    assert set(servers) == {False, True}
    assert manager._stdio_refusal(servers[False]) is None
    assert "inside the agent workspace" in (manager._stdio_refusal(servers[True]) or "")
    asyncio.run(manager.shutdown())


def test_stdio_cwd_is_parsed_from_every_spec_format(tmp_path: Path) -> None:
    yaml_file = tmp_path / "agent.yaml"
    parsed = parser._parse_stdio_mcp_server(
        "notes", {"command": "notes-mcp", "cwd": "/opt/notes"}, yaml_file, expand_env=False
    )
    assert parsed.cwd == "/opt/notes"
    # Relative and ~ paths load; they are resolved when the server starts.
    for declared in ("notes", "~/notes"):
        relative = parser._parse_stdio_mcp_server(
            "notes", {"command": "notes-mcp", "cwd": declared}, yaml_file, expand_env=False
        )
        assert relative.cwd == declared
    assert (
        parser._parse_stdio_mcp_server(
            "notes", {"command": "notes-mcp", "cwd": 3}, yaml_file, expand_env=False
        ).cwd
        is None
    )
    # cwd on an http or registry entry is ignored, not a load error.
    http = parser._parse_http_mcp_server(
        "notes", {"url": "https://example.com/mcp", "cwd": "/opt"}, yaml_file, expand_env=False
    )
    assert http.cwd is None
    registry = parser._parse_registry_mcp_server("notes", {"cwd": "/opt"}, "agent.yaml")
    assert registry.cwd is None
    inline = parser._parse_inline_mcp_servers(
        {"notes": {"type": "mcp", "command": "notes-mcp", "cwd": "/opt/notes"}}, expand_env=False
    )
    assert inline[0].cwd == "/opt/notes"

    assert loader._mcp_cwd("notes", "/opt/notes") == "/opt/notes"
    assert loader._mcp_cwd("notes", None) is None
    assert loader._mcp_cwd("notes", "notes") == "notes"
    assert loader._mcp_cwd("notes", 3) is None
    translated = omnigent_spec._translate_mcp_tool_from_def(
        "notes", MCPTool(name="notes", command="notes-mcp", cwd="/opt/notes")
    )
    assert translated.cwd == "/opt/notes"
    assert omnigent_spec._mcp_server_to_mcp_tool(translated).cwd == "/opt/notes"


def test_uv_project_is_parsed_from_tools_sandbox() -> None:
    assert parser._parse_sandbox_config({"uv_project": "/opt/tools"}).uv_project == "/opt/tools"
    assert parser._parse_sandbox_config({}).uv_project is None
    with pytest.raises(ValueError, match="absolute path"):
        parser._parse_sandbox_config({"uv_project": "tools"})
    assert SandboxConfig().uv_project is None


def test_npx_refusal_says_how_to_run_the_registry_copy(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "tsx").write_text("")
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)
    config = MCPServerConfig(
        name="notes", transport="stdio", command="npx", args=["-y", "tsx", "/opt/s.mjs"]
    )
    server = SimpleNamespace(config=config, checks_declared_cwd=False, isolated=True, cwd=None)
    error = manager._stdio_refusal(server)  # type: ignore[arg-type]
    assert error is not None and "pin a version, such as tsx@4" in error


def test_declared_uv_project_gets_a_runner_owned_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(local_tools.tempfile, "tempdir", str(temp_root))
    data_root = tmp_path / "data"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_root))
    launched: list[dict[str, object]] = []

    class _Launched(Exception):
        pass

    def fake_popen(_cmd: object, **kwargs: object) -> None:
        launched.append(kwargs)
        raise _Launched

    monkeypatch.setattr(local_tools.subprocess, "Popen", fake_popen)
    project = tmp_path / "project"
    project.mkdir()
    project.chmod(0o555)  # read-only: uv must not create .venv here
    tool = _local_tool(isolate=True, uv_project=str(project))
    with pytest.raises(_Launched):
        tool._invoke_subprocess(["uv", "run"], b"{}", workspace=tmp_path / "workspace")
    env = launched[0]["env"]
    cwd = launched[0]["cwd"]
    assert isinstance(env, dict) and isinstance(cwd, str)
    environment = Path(env["UV_PROJECT_ENVIRONMENT"])
    assert not environment.is_relative_to(project) and not environment.is_relative_to(cwd)
    tool.shutdown()
    assert not Path(cwd).exists()
    # The runner builds a ToolManager per call; the next tool reuses the project's environment.
    environment.mkdir(parents=True, exist_ok=True)
    again = _local_tool(isolate=True, uv_project=str(project))
    with pytest.raises(_Launched):
        again._invoke_subprocess(["uv", "run"], b"{}", workspace=tmp_path / "workspace")
    assert launched[-1]["env"]["UV_PROJECT_ENVIRONMENT"] == str(environment)  # type: ignore[index]
    assert launched[-1]["env"]["_AP_UV_PROJECT_ENVIRONMENT_SET"] == "1"  # type: ignore[index]
    again.shutdown()
    # Kept like a cache under one owner-only root that every runner process of this user shares:
    # zygote-forked runners end in os._exit, so nothing removes it at exit. It is under the data
    # directory, not the temp dir, where temp cleaners would age its files out.
    assert environment.is_dir()
    assert environment.parent == data_root / "uv-projects"
    assert not environment.is_relative_to(temp_root)
    assert environment.parent.stat().st_mode & 0o777 == 0o700
    other = tmp_path / "other-project"
    other.mkdir()
    assert local_tools._uv_project_environment(str(other), tmp_path / "private") != environment
    launched.clear()
    # Without a declared project uv has no project environment to place.
    plain = _local_tool(isolate=True)
    with pytest.raises(_Launched):
        plain._invoke_subprocess(["uv", "run"], b"{}", workspace=tmp_path)
    assert "UV_PROJECT_ENVIRONMENT" not in launched[0]["env"]  # type: ignore[operator]
    plain.shutdown()


def test_tool_runner_reanchors_relative_pythonpath_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher_dir = tmp_path / "launcher"
    workspace = tmp_path / "workspace"
    launcher_dir.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(launcher_dir)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([".", "src", "/opt/abs"]))
    # What the interpreter built at startup: relative entries made absolute against the launcher.
    monkeypatch.setattr(
        sys, "path", [str(launcher_dir), str(launcher_dir / "src"), "/opt/abs", "/usr/lib/python"]
    )
    monkeypatch.setenv("_AP_TOOL_CWD", str(workspace))
    _runner._enter_tool_cwd()
    assert sys.path == [str(workspace), str(workspace / "src"), "/opt/abs", "/usr/lib/python"]


def test_tool_runner_drops_the_launcher_uv_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("_AP_TOOL_CWD", str(tmp_path))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "env"))
    monkeypatch.setenv("_AP_UV_PROJECT_ENVIRONMENT_SET", "1")
    monkeypatch.chdir(tmp_path)
    _runner._enter_tool_cwd()
    # The tool's own ``uv run`` in its project uses that project's .venv.
    assert "UV_PROJECT_ENVIRONMENT" not in os.environ
    assert "_AP_UV_PROJECT_ENVIRONMENT_SET" not in os.environ


def test_tool_runner_keeps_an_operator_uv_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("_AP_TOOL_CWD", str(tmp_path))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "operator-env"))
    monkeypatch.delenv("_AP_UV_PROJECT_ENVIRONMENT_SET", raising=False)
    monkeypatch.chdir(tmp_path)
    _runner._enter_tool_cwd()
    assert os.environ["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / "operator-env")


def test_uv_environments_root_falls_back_when_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_root = tmp_path / "data"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_root))
    placed = data_root / "uv-projects"
    placed.mkdir(parents=True)
    placed.chmod(0o777)
    private = tmp_path / "private"
    # An unsafe shared root is not used; the call keeps its environment in its own private dir.
    assert local_tools._uv_project_environment(str(tmp_path / "project"), private) == (
        private / "uv-project-environment"
    )


def test_uv_environments_root_falls_back_when_unwritable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocker = tmp_path / "data"
    blocker.write_text("not a directory")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(blocker))
    private = tmp_path / "private"
    assert local_tools._uv_project_environment(str(tmp_path / "project"), private) == (
        private / "uv-project-environment"
    )


def test_uv_environments_root_falls_back_when_data_dir_is_relative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # uv would resolve a relative environment against the declared project, so it is not used.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", "reldata")
    monkeypatch.setattr(local_tools, "_warned_uv_roots", set())
    private = tmp_path / "private"
    with caplog.at_level(logging.WARNING, logger=local_tools._logger.name):
        first = local_tools._uv_project_environment(str(tmp_path / "project"), private)
        second = local_tools._uv_project_environment(str(tmp_path / "project"), private)
    assert first == second == private / "uv-project-environment"
    assert first.is_absolute()
    assert not (tmp_path / "reldata").exists()
    assert sum("not an absolute path" in r.getMessage() for r in caplog.records) == 1


def test_refused_server_is_not_retried_on_each_listing(
    monkeypatch: pytest.MonkeyPatch, fake_connection: list[object], tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "notes-mcp").write_text("")
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=tmp_path)
    checks: list[str] = []
    refusal = manager._stdio_refusal
    monkeypatch.setattr(
        manager,
        "_stdio_refusal",
        lambda server: checks.append(server.config.name) or refusal(server),
    )
    config = MCPServerConfig(name="notes", transport="stdio", command="npx", args=["notes-mcp"])
    spec = SimpleNamespace(os_env=_SANDBOXED, mcp_servers=[config])

    first = asyncio.run(manager.schemas_for(spec))  # type: ignore[arg-type]
    second = asyncio.run(manager.schemas_for(spec))  # type: ignore[arg-type]

    for result in (first, second):
        assert "notes-mcp" in result.failures["notes"]
    assert checks == ["notes"]
    assert fake_connection == []
    asyncio.run(manager.shutdown())


def test_declared_cwd_of_an_isolated_server_expands_home_and_falls_back_privately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, _FEATURE)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    manager = mcp_manager.RunnerMcpManager(stdio_cwd=workspace)
    sandboxed = SimpleNamespace(os_env=_SANDBOXED)

    expanded = _entry_for(
        manager,
        sandboxed,
        MCPServerConfig(name="a", transport="stdio", command="notes-mcp", cwd="~/notes"),
    )
    assert expanded.cwd == home / "notes" and expanded.checks_declared_cwd
    assert manager._stdio_refusal(expanded) is None

    missing = _entry_for(
        manager,
        sandboxed,
        MCPServerConfig(
            name="b", transport="stdio", command="notes-mcp", cwd=str(tmp_path / "gone")
        ),
    )
    # Not the workspace: the runner-private directory, with the isolated token checks.
    assert missing.cwd == manager._isolated_cwd and missing.cwd != workspace
    assert missing.isolated and not missing.checks_declared_cwd

    relative = _entry_for(
        manager,
        sandboxed,
        MCPServerConfig(name="c", transport="stdio", command="notes-mcp", cwd="tools"),
    )
    assert "not an absolute path" in (manager._stdio_refusal(relative) or "")
    asyncio.run(manager.shutdown())
