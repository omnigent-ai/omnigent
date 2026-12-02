"""SDK lifecycle faults must target only the caller's selected CLI processes."""

from __future__ import annotations

from unittest.mock import Mock

import psutil
import pytest

from tests._helpers.claude_sdk import claude_sdk_cli_processes


@pytest.mark.parametrize("agent_name", [None, "fixture-agent"])
def test_cli_discovery_excludes_other_models_programs_and_agents(
    monkeypatch: pytest.MonkeyPatch, agent_name: str | None
) -> None:
    processes = []
    for pid, name, model, agent in [
        (1, "claude", "unique-model", "fixture-agent"),
        (2, "claude", "unique-model", "other-agent"),
        (3, "claude", "other-model", "fixture-agent"),
        (4, "other-tool", "unique-model", "fixture-agent"),
    ]:
        process = Mock(pid=pid)
        process.name.return_value = name
        process.cmdline.return_value = [
            f"/bin/{name}",
            "--model",
            model,
            "--output-format",
            "stream-json",
        ]
        process.environ.return_value = {"HARNESS_CLAUDE_SDK_AGENT_NAME": agent}
        processes.append(process)
    inaccessible = Mock(pid=5)
    inaccessible.name.side_effect = psutil.AccessDenied(5)
    processes.append(inaccessible)
    root = Mock()
    root.children.return_value = processes
    constructor = Mock(return_value=root)
    monkeypatch.setattr("tests._helpers.claude_sdk.psutil.Process", constructor)

    selected = claude_sdk_cli_processes(100, model="unique-model", agent_name=agent_name)

    assert set(selected) == ({1, 2} if agent_name is None else {1})
    assert selected[1] is processes[0]
    constructor.assert_called_once_with(100)
    root.children.assert_called_once_with(recursive=True)


@pytest.mark.parametrize("error", [psutil.NoSuchProcess(100), psutil.AccessDenied(100)])
def test_unavailable_runner_has_no_cli_fault_targets(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr("tests._helpers.claude_sdk.psutil.Process", Mock(side_effect=error))
    assert claude_sdk_cli_processes(100, model="unique-model") == {}
