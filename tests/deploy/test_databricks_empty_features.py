"""Databricks Apps feature configuration reaches the bundle intact."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY_PY = _ROOT / "deploy" / "databricks" / "deploy.py"


@pytest.fixture(scope="module")
def deploy_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_databricks_deploy_features", _DEPLOY_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _args(features: str) -> Namespace:
    return Namespace(
        app_name="omnigent",
        lakebase_branch="projects/omnigent/branches/production",
        lakebase_database="projects/omnigent/branches/production/databases/databricks-postgres",
        volume_name="main.omnigent.artifacts",
        otel_table_schema="main.omnigent_logs",
        features=features,
        target="prod",
        profile=None,
    )


@pytest.mark.parametrize(
    ("features", "expected"),
    [
        ("", " "),
        ("   ", " "),
        ("usage_page", "usage_page"),
        ("usage_page,harness_install", "usage_page,harness_install"),
        ("usage_page,canvas,-automations_v2", "usage_page,canvas,-automations_v2"),
    ],
)
def test_bundle_env_carries_the_feature_list_verbatim(
    deploy_mod: ModuleType, features: str, expected: str
) -> None:
    args = _args(features)

    # The Databricks CLI splits `--var` values on commas, so the feature list
    # must not travel as a `--var` pair at all.
    assert not any(value.startswith("features=") for value in deploy_mod._bundle_vars(args))
    assert deploy_mod._bundle_env(args)["BUNDLE_VAR_features"] == expected


def test_bundle_env_keeps_the_parent_environment(
    deploy_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "dev")

    env = deploy_mod._bundle_env(_args("canvas"))

    assert env["DATABRICKS_CONFIG_PROFILE"] == "dev"


def test_bind_passes_multi_feature_list_through_the_environment(
    deploy_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_ensure_bound` runs `databricks bundle deployment bind` with the features env."""
    sdk = ModuleType("databricks.sdk")
    sdk.WorkspaceClient = MagicMock()  # type: ignore[attr-defined]
    errors = ModuleType("databricks.sdk.errors")
    platform = ModuleType("databricks.sdk.errors.platform")
    platform.NotFound = type("NotFound", (Exception,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", MagicMock(sdk=sdk))
    monkeypatch.setitem(sys.modules, "databricks.sdk", sdk)
    monkeypatch.setitem(sys.modules, "databricks.sdk.errors", errors)
    monkeypatch.setitem(sys.modules, "databricks.sdk.errors.platform", platform)
    monkeypatch.setattr(deploy_mod, "_deploy_dir", lambda: _ROOT)

    calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(deploy_mod.subprocess, "run", fake_run)

    deploy_mod._ensure_bound(_args("usage_page,canvas"))

    bind_calls = [
        c for c in calls if c["cmd"][:4] == ["databricks", "bundle", "deployment", "bind"]
    ]
    assert len(bind_calls) == 1
    call = bind_calls[0]
    assert call["env"]["BUNDLE_VAR_features"] == "usage_page,canvas"
    assert not any(str(part).startswith("features=") for part in call["cmd"])


def _is_call_to(node: ast.expr | None, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name


def test_every_bundle_invocation_passes_the_feature_env() -> None:
    """Each subprocess that spreads `_bundle_vars` must also pass `env=_bundle_env(args)`.

    `bundle deploy` and `bundle run` live in `main()`, which needs a live
    workspace, so this guards them statically: dropping the env from any one
    of them would silently fall back to the bundle's empty `features` default.
    """
    bundle_calls = [
        node
        for node in ast.walk(ast.parse(_DEPLOY_PY.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and any(
            isinstance(element, ast.Starred) and _is_call_to(element.value, "_bundle_vars")
            for argument in node.args
            if isinstance(argument, ast.List)
            for element in argument.elts
        )
    ]
    # bind, deploy, and run.
    assert len(bundle_calls) == 3
    for call in bundle_calls:
        env = next((kw.value for kw in call.keywords if kw.arg == "env"), None)
        assert _is_call_to(env, "_bundle_env"), (
            f"bundle call at line {call.lineno} does not pass env=_bundle_env(args)"
        )
