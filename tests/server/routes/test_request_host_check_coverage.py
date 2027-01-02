"""Pin resolver groups, named check sites, and the helper callers."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ROUTES = "omnigent/server/routes/"
FACTORY = "omnigent/factory/"
RESOLVERS = {"resolve_host_owner", "resolve_host_launch"}

# Path and query host selection uses HostAccessCheck.
PATH_QUERY = {
    (ROUTES + path, function, resolver): 1
    for path, function, resolver in [
        (
            "chrome_browser_setup.py",
            "create_chrome_browser_setup_router.owned_host_by_id",
            "resolve_host_owner",
        ),
        (
            "harness_startup.py",
            "create_harness_startup_router.get_harness_startup",
            "resolve_host_owner",
        ),
        ("hosts.py", "create_hosts_router.launch_runner", "resolve_host_launch"),
        ("mcp_servers.py", "create_mcp_servers_router.get_mcp_servers", "resolve_host_owner"),
        (
            "mcp_servers.py",
            "create_mcp_servers_router.set_mcp_server_enabled",
            "resolve_host_owner",
        ),
        ("mcp_tools.py", "create_mcp_tools_router.get_mcp_tools", "resolve_host_owner"),
        ("plugins.py", "create_plugins_router.get_plugins", "resolve_host_owner"),
        (
            "skill_content.py",
            "create_skill_content_router.get_skill_content",
            "resolve_host_owner",
        ),
        ("skills.py", "create_skills_router.get_skills", "resolve_host_owner"),
    ]
}
BACKGROUND = {
    (
        "omnigent/server/scheduled/fire.py",
        "_make_connected_host_dispatch._dispatch",
        "resolve_host_launch",
    ): 1,
}
# Saved overrides and background creates also retain launch admission.
DOWNSTREAM = {
    (
        FACTORY + "identity_sessions.py",
        "_start_identity_session.host_native_agent",
        "resolve_host_owner",
    ): 1,
    (
        ROUTES + "_session_create_validation.py",
        "validate_factory_project_runtime_config",
        "resolve_host_owner",
    ): 1,
    (
        ROUTES + "_session_harness_readiness.py",
        "validate_create_harness_readiness",
        "resolve_host_owner",
    ): 1,
    (ROUTES + "_sessions/orchestration.py", "_routing_host_for_create", "resolve_host_owner"): 1,
    (ROUTES + "imports.py", "create_imports_router._persist_import", "resolve_host_owner"): 1,
    (
        ROUTES + "imports.py",
        "create_imports_router._resolve_import_target",
        "resolve_host_owner",
    ): 1,
    (
        ROUTES + "scheduled_tasks.py",
        "create_scheduled_tasks_router._validate_launch_inputs",
        "resolve_host_owner",
    ): 1,
    (
        ROUTES + "sessions/routes_core.py",
        "register_core_routes._bind_and_launch_on_caller_host",
        "resolve_host_launch",
    ): 1,
    (
        ROUTES + "sessions/routes_resources.py",
        "register_resources_routes.transfer_session_terminal",
        "resolve_host_owner",
    ): 1,
}
# This request derives its host from an existing session and retains ownership checks.
SESSION_DERIVED = {
    (
        ROUTES + "chrome_browser_setup.py",
        "create_chrome_browser_setup_router.owned_host",
        "resolve_host_owner",
    ): 1,
}
# Admission belongs to the callers of this read-only helper.
HELPERS = {
    (ROUTES + "_host_launch.py", "resolve_host_launch", "resolve_host_owner"): 1,
}

ENTRIES = (
    {
        (ROUTES + "imports.py", "create_imports_router." + name): 1
        for name in ("import_session", "import_local_sessions", "import_local_sessions_stream")
    }
    | {
        (ROUTES + "projects.py", "create_projects_router." + name): 2
        for name in ("create_project", "update_project")
    }
    | {
        (FACTORY + "module.py", "create_factory_router.set_factory"): 2,
        (ROUTES + "sessions/routes_core.py", "register_core_routes._create_session"): 3,
        (
            ROUTES + "sessions/routes_core.py",
            "register_core_routes._create_bundled_session_from_multipart",
        ): 3,
        (ROUTES + "scheduled_tasks.py", "create_scheduled_tasks_router._create_task"): 4,
        (ROUTES + "scheduled_tasks.py", "create_scheduled_tasks_router._update_task"): 4,
        (
            ROUTES + "sessions/routes_resources.py",
            "register_resources_routes.transfer_session_terminal",
        ): 5,
        (FACTORY + "identity_routes.py", "create_identity_router.create_identity"): 6,
        (FACTORY + "identity_routes.py", "create_identity_router.update_identity"): 6,
        (ROUTES + "sessions/routes_core.py", "register_core_routes._fork_session"): 7,
        (
            ROUTES + "sessions/routes_core.py",
            "register_core_routes.move_session_to_managed_host",
        ): 8,
    }
)


CALLER_HOST_WRITES = {
    (ROUTES + "projects.py", "update_project"): (
        "manager.principal_id if manager is not None else user_id",
        "_validate_factory_runtime",
    ),
    (FACTORY + "identity_routes.py", "create_identity"): ("caller.principal_id", "run"),
    (FACTORY + "identity_routes.py", "update_identity"): ("caller.principal_id", "run"),
}


CHECK_SITES = set(ENTRIES) | {
    (ROUTES + "scheduled_tasks.py", "create_scheduled_tasks_router._validate_launch_inputs"),
    (ROUTES + "_session_create_validation.py", "validate_uploaded_bundle_host_workspace"),
}

HELPER_CALLERS = {
    "start_identity_session": {
        (FACTORY + "identity_routes.py", "create_identity_router.create_identity"),
        (FACTORY + "identity_sessions.py", "create_identity_session_router.start_session"),
        (FACTORY + "tools.py", "_start"),
    },
    "validate_factory_project_runtime_config": {
        (FACTORY + "module.py", "create_factory_router.set_factory"),
        (FACTORY + "identity_placement.py", "PlacementChoices.validate_runtime"),
        (ROUTES + "projects.py", "create_projects_router._validate_factory_runtime"),
    },
    "_validate_factory_runtime": {
        (ROUTES + "projects.py", "create_projects_router.create_project"),
        (ROUTES + "projects.py", "create_projects_router.update_project"),
    },
    "_validate_launch_inputs": {
        (ROUTES + "scheduled_tasks.py", "create_scheduled_tasks_router._create_task"),
        (ROUTES + "scheduled_tasks.py", "create_scheduled_tasks_router._update_task"),
    },
    "validate_uploaded_bundle_host_workspace": {
        (
            ROUTES + "sessions/routes_core.py",
            "register_core_routes._create_bundled_session_from_multipart",
        ),
    },
}
CALL_TARGETS = RESOLVERS | {"check_request_host"} | HELPER_CALLERS.keys()


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return _name(node.value) + "." + node.attr
    return ""


def _calls(tree: ast.Module) -> list[tuple[str, str, bool]]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name

    def resolve(node: ast.AST) -> str:
        value = _name(node)
        seen = set()
        while value not in seen:
            seen.add(value)
            head, dot, tail = value.partition(".")
            resolved = aliases.get(value, aliases.get(head, head) + dot + tail)
            if resolved == value:
                break
            value = resolved
        return value.rsplit(".", 1)[-1]

    # Assignment aliases can refer to imports or to earlier aliases.
    for _ in range(len(list(ast.walk(tree)))):
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                value = resolve(node.value)
                if value not in CALL_TARGETS | {"to_thread"}:
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    name = _name(target)
                    if name and aliases.get(name) != value:
                        aliases[name] = value
                        changed = True
        if not changed:
            break

    calls: list[tuple[str, str, bool]] = []

    def walk(node: ast.AST, qualified: tuple[str, ...] = (), awaited: bool = False) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            qualified += (node.name,)
        if isinstance(node, ast.Call):
            name = resolve(node.func)
            if name == "to_thread" and node.args:
                name = resolve(node.args[0])
                awaited = False
            if name in CALL_TARGETS:
                calls.append((".".join(qualified), name, awaited))
        for child in ast.iter_child_nodes(node):
            walk(child, qualified, isinstance(node, ast.Await))

    walk(tree)
    return calls


def test_request_host_check_coverage() -> None:
    """The helper-caller pin counts call sites; it does not prove call order."""
    groups = [PATH_QUERY, BACKGROUND, DOWNSTREAM, SESSION_DERIVED, HELPERS]
    expected: Counter[tuple[str, str, str]] = Counter()
    for group in groups:
        assert expected.keys().isdisjoint(group)
        expected.update(group)
    actual: Counter[tuple[str, str, str]] = Counter()
    checks: Counter[tuple[str, str]] = Counter()
    helper_callers: Counter[tuple[str, str, str]] = Counter()
    for path in sorted((ROOT / "omnigent").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for function, name, awaited in _calls(ast.parse(path.read_text())):
            if name in RESOLVERS:
                actual[relative, function, name] += 1
            elif name in HELPER_CALLERS:
                helper_callers[relative, function, name] += 1
            elif relative != ROUTES + "_request_host_check.py":
                key = (relative, function)
                assert key in CHECK_SITES, ("unexpected request host check", key)
                assert awaited, ("request host check must be awaited", key)
                checks[key] += 1
    assert actual == expected, {"new_or_extra": actual - expected, "stale": expected - actual}
    assert checks == Counter(dict.fromkeys(CHECK_SITES, 1))
    expected_callers = Counter(
        {
            (path, function, helper): 1
            for helper, callers in HELPER_CALLERS.items()
            for path, function in callers
        }
    )
    assert helper_callers == expected_callers, {
        "new_or_extra": helper_callers - expected_callers,
        "stale": expected_callers - helper_callers,
    }
    assert set(ENTRIES.values()) == set(range(1, 9))


def test_named_host_writes_check_the_caller_before_resolution() -> None:
    for (path, function), (principal, downstream) in CALLER_HOST_WRITES.items():
        tree = ast.parse((ROOT / path).read_text())
        route = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == function
        )
        calls = [node for node in ast.walk(route) if isinstance(node, ast.Call)]
        check = next(node for node in calls if _name(node.func) == "check_request_host")
        assert ast.unparse(check.args[1]) == principal
        resolution = next(node for node in calls if _name(node.func) == downstream)
        assert check.lineno < resolution.lineno
        if function == "update_project":
            access = next(
                node for node in calls if node.args and _name(node.args[0]) == "_project_to_update"
            )
            assert access.lineno < check.lineno


def test_resolver_alias_inventory() -> None:
    tree = ast.parse("""
import asyncio as tasks
import omnigent.server.routes._host_launch as launches
from omnigent.server.routes._host_launch import resolve_host_owner as owner
from asyncio import to_thread as worker
lookup = owner
async def entry():
    owner()
    lookup()
    launches.resolve_host_launch()
    await worker(lookup)
    await tasks.to_thread(launches.resolve_host_launch)
""")
    assert Counter((function, resolver) for function, resolver, _ in _calls(tree)) == {
        ("entry", "resolve_host_owner"): 3,
        ("entry", "resolve_host_launch"): 2,
    }
