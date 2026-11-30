"""Empty Databricks Apps feature configuration remains deployable."""

from __future__ import annotations

import importlib.util
import sys
from argparse import Namespace
from pathlib import Path
from types import ModuleType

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


@pytest.mark.parametrize(
    ("features", "expected"),
    [
        ("", " "),
        ("   ", " "),
        ("usage_page,harness_install", "usage_page,harness_install"),
    ],
)
def test_bundle_vars_provide_a_valid_empty_feature_source(
    deploy_mod: ModuleType, features: str, expected: str
) -> None:
    args = Namespace(
        app_name="omnigent",
        lakebase_branch="projects/omnigent/branches/production",
        lakebase_database="projects/omnigent/branches/production/databases/databricks-postgres",
        volume_name="main.omnigent.artifacts",
        otel_table_schema="main.omnigent_logs",
        features=features,
    )

    values = deploy_mod._bundle_vars(args)

    assert values[-2:] == ["--var", f"features={expected}"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", " "),
        ("  ", " "),
        ("https://example.com/api/2.0/omnigent", "https://example.com/api/2.0/omnigent"),
    ],
)
def test_bundle_vars_carry_the_slack_automation_url(
    deploy_mod: ModuleType, url: str, expected: str
) -> None:
    args = Namespace(
        app_name="omnigent",
        lakebase_branch="projects/omnigent/branches/production",
        lakebase_database="projects/omnigent/branches/production/databases/databricks-postgres",
        volume_name="main.omnigent.artifacts",
        otel_table_schema="main.omnigent_logs",
        features="",
        slack_automation_api_url=url,
    )

    values = deploy_mod._bundle_vars(args)

    assert values[-4:-2] == ["--var", f"slack_automation_api_url={expected}"]


def test_every_app_env_sets_the_slack_automation_url() -> None:
    """Both the default and the no-OTel env lists pass the Slack automation API to the app."""
    import yaml

    bundle = yaml.safe_load((_ROOT / "deploy" / "databricks" / "databricks.yml").read_text())
    env_lists = [bundle["variables"]["app_env"]["default"]]
    env_lists += [
        target["variables"]["app_env"]
        for target in bundle["targets"].values()
        if "app_env" in (target.get("variables") or {})
    ]
    assert len(env_lists) >= 2
    for env in env_lists:
        assert {
            "name": "OMNIGENT_SLACK_AUTOMATION_API_URL",
            "value": "${var.slack_automation_api_url}",
        } in env
