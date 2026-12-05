"""The runner's tool subprocesses start from an allow-list environment."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from omnigent.runner import child_env, pr_resource
from omnigent.runner.child_env import runner_subprocess_env
from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

_RUNNER_ROOT = Path(__file__).resolve().parents[2] / "omnigent" / "runner"

# Runner subprocesses that run an agent CLI or a harness bridge and need the
# provider credentials the runner was launched with. They are not git or forge
# tools, so the allow-list does not apply to them. Each is named here with its
# reason, so the guard fails if one moves or a new one appears.
_DELIBERATE_INHERITANCE: dict[tuple[str, str], str] = {
    (
        "background_titles/claude_native.py",
        "generate_background_title",
    ): "Claude title CLI; built from dict(os.environ) plus its own terminal env",
    (
        "background_titles/codex_native.py",
        "generate_background_title",
    ): "Codex title CLI; environment built from the native server's own env",
    (
        "transports/uds.py",
        "__enter__",
    ): "harness bridge over a Unix socket; inherits the runner environment",
    (
        "transports/tcp.py",
        "__enter__",
    ): "harness bridge over TCP; inherits the runner environment",
}

_SUBPROCESS_CALLS = {
    ("subprocess", "run"),
    ("subprocess", "Popen"),
    ("subprocess", "check_output"),
    ("subprocess", "check_call"),
    ("subprocess", "call"),
    ("asyncio", "create_subprocess_exec"),
    ("asyncio", "create_subprocess_shell"),
}


def test_allow_list_keeps_tool_basics_and_drops_credentials() -> None:
    """Base names and prefixes survive; provider tokens and runner secrets do not."""
    source = {
        "PATH": "/usr/bin",
        "HOME": "/home/tool",
        "LC_ALL": "C.UTF-8",
        "HTTPS_PROXY": "http://proxy.example.com:3128",
        "ANTHROPIC_API_KEY": "provider-canary",
        "GITHUB_TOKEN": "forge-canary",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "binding-canary",
    }

    env = runner_subprocess_env(source=source)

    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/tool",
        "LC_ALL": "C.UTF-8",
        "HTTPS_PROXY": "http://proxy.example.com:3128",
    }


def test_a_caller_can_allow_a_named_variable_but_never_a_runner_secret() -> None:
    """``allow_exact`` admits what a tool needs; runner auth secrets stay out regardless.

    :returns: None.
    """
    source = {
        "AZURE_CONFIG_DIR": "/home/tool/.azure",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "binding-canary",
    }

    env = runner_subprocess_env(
        allow_exact=("AZURE_CONFIG_DIR", RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR),
        source=source,
    )

    assert env == {"AZURE_CONFIG_DIR": "/home/tool/.azure"}


def test_extra_values_are_added_last() -> None:
    """Explicit extras override the filtered environment, e.g. the no-prompt git settings."""
    env = runner_subprocess_env(
        source={"PATH": "/usr/bin"}, extra={"GIT_TERMINAL_PROMPT": "0", "PATH": "/opt/bin"}
    )

    assert env == {"PATH": "/opt/bin", "GIT_TERMINAL_PROMPT": "0"}


def test_pr_git_probe_runs_with_the_allow_list_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A git call in the PR resource does not inherit a provider token.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Working directory for the call.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-canary")
    seen: dict[str, object] = {}

    def _capture(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(pr_resource.subprocess, "run", _capture)

    pr_resource._git_output(["status"], cwd=str(tmp_path))

    env = seen["env"]
    assert isinstance(env, dict)
    assert "ANTHROPIC_API_KEY" not in env
    assert "PATH" in env


def test_gh_calls_keep_the_sandbox_scrub_of_forge_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside a sandbox the forge tokens are removed; outside it the developer's login keeps them.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.runner import github_resource

    monkeypatch.setenv("GITHUB_TOKEN", "forge-canary")
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: True)
    sandboxed = github_resource._gh_invocation(["auth", "status"], token=None, host=None)
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)
    local = github_resource._gh_invocation(["auth", "status"], token=None, host=None)

    assert sandboxed.env is not None and "GITHUB_TOKEN" not in sandboxed.env
    assert local.env is not None and local.env.get("GITHUB_TOKEN") == "forge-canary"


def _enclosing_function(
    tree: ast.Module, target: ast.AST
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """Return the innermost function that contains *target*.

    :param tree: Module tree to search.
    :param target: The node to locate.
    :returns: The enclosing function definition, or ``None`` at module level.
    """
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            child is target for child in ast.walk(node)
        ):
            if best is None or any(child is best for child in ast.walk(node)):
                best = node
    return best


def _env_is_allow_list(value: ast.expr, function: ast.AST | None) -> bool:
    """Whether an ``env=`` value comes from :func:`runner_subprocess_env`.

    :param value: The keyword's value expression.
    :param function: The enclosing function, used to follow a local name.
    :returns: ``True`` when the value, or the local it names, calls the helper.
    """

    def calls_helper(node: ast.AST) -> bool:
        return any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "runner_subprocess_env"
            for child in ast.walk(node)
        )

    if calls_helper(value):
        return True
    if isinstance(value, ast.Dict):
        # ``{**allow_listed_env, "EXTRA": "1"}`` keeps the allow-list and adds extras.
        return any(
            key is None and _env_is_allow_list(unpacked, function)
            for key, unpacked in zip(value.keys, value.values, strict=True)
        )
    if isinstance(value, ast.Name) and function is not None:
        return any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == value.id for t in node.targets)
            and calls_helper(node.value)
            for node in ast.walk(function)
        )
    return False


def _runner_subprocess_sites() -> list[tuple[str, str, int, ast.Call, ast.AST | None]]:
    """Every subprocess call in the runner package.

    :returns: ``(relative_path, function_name, line, call, enclosing_function)`` tuples.
    """
    sites = []
    for path in sorted(_RUNNER_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            base = node.func.value
            if not isinstance(base, ast.Name):
                continue
            if (base.id, node.func.attr) not in _SUBPROCESS_CALLS:
                continue
            function = _enclosing_function(tree, node)
            sites.append(
                (
                    path.relative_to(_RUNNER_ROOT).as_posix(),
                    function.name if function is not None else "<module>",
                    node.lineno,
                    node,
                    function,
                )
            )
    return sites


def test_every_runner_subprocess_call_uses_the_allow_list_environment() -> None:
    """Each runner subprocess passes ``env=`` from the helper, or is a named exemption."""
    unmanaged: list[str] = []
    exempt_seen: set[tuple[str, str]] = set()
    for relative, function_name, line, call, function in _runner_subprocess_sites():
        key = (relative, function_name)
        if key in _DELIBERATE_INHERITANCE:
            exempt_seen.add(key)
            continue
        env_keyword = next((kw for kw in call.keywords if kw.arg == "env"), None)
        if env_keyword is None or not _env_is_allow_list(env_keyword.value, function):
            unmanaged.append(f"{relative}:{line} in {function_name}")

    assert unmanaged == [], "subprocess calls not using runner_subprocess_env:\n" + "\n".join(
        unmanaged
    )
    stale = sorted(set(_DELIBERATE_INHERITANCE) - exempt_seen)
    assert stale == [], f"exemptions that no longer match a call site: {stale}"


def test_the_helper_module_is_the_only_definition_of_the_allow_list() -> None:
    """Callers import the helper; no second allow-list is defined under the runner.

    :returns: None.
    """
    defining = [
        path.relative_to(_RUNNER_ROOT).as_posix()
        for path in _RUNNER_ROOT.rglob("*.py")
        if "def runner_subprocess_env" in path.read_text(encoding="utf-8")
    ]
    assert defining == ["child_env.py"]
    assert child_env.FORGE_TOKEN_ENV_NAMES
