"""``allowed_harnesses`` and ``inherit_parent_harness`` survive spec loading."""

from pathlib import Path

import pytest

from omnigent.chat import _bundle_agent
from omnigent.errors import OmnigentError
from omnigent.models.model_catalog import spec_allowed_harnesses, spec_inherits_parent_harness
from omnigent.spec import load
from omnigent.spec.omnigent import agent_def_to_agent_spec, agent_spec_to_agent_def
from tests.spec.test_pi_context_files import _write_agent


@pytest.mark.parametrize("directory", [False, True], ids=["yaml", "bundle"])
def test_harness_choices_survive_bundle_transport(tmp_path: Path, directory: bool) -> None:
    executor = {
        "harness": "claude-sdk",
        "model": "databricks-claude-sonnet-4-6",
        "allowed_harnesses": ["genie", "codex"],
        "inherit_parent_harness": True,
    }
    path = _write_agent(tmp_path, directory=directory, executor=executor)

    spec = load(_bundle_agent(path), dest=tmp_path / "uploaded")

    for candidate in (spec, agent_def_to_agent_spec(agent_spec_to_agent_def(spec))):
        assert spec_allowed_harnesses(candidate) == ("genie", "codex")
        assert spec_inherits_parent_harness(candidate) is True


@pytest.mark.parametrize("directory", [False, True], ids=["yaml", "bundle"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("allowed_harnesses", "genie"),
        ("allowed_harnesses", ["genie", 3]),
        ("inherit_parent_harness", "true"),
    ],
)
def test_harness_choices_reject_malformed_values(
    tmp_path: Path, directory: bool, key: str, value: object
) -> None:
    executor = {"harness": "claude-sdk", "model": "databricks-claude-sonnet-4-6", key: value}
    path = _write_agent(tmp_path, directory=directory, executor=executor)

    with pytest.raises((OmnigentError, ValueError), match=rf"{key}.*must be"):
        load(path)
