"""Tests for UTF-8-safe ``sys_os_*`` tool result serialization."""

from __future__ import annotations

import json
import logging
from typing import cast

import pytest

from omnigent.inner.os_env import OSEnvironment
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.os_env import SysOsReadTool, SysOsShellTool


class _FakeOSEnvironment:
    def __init__(
        self,
        result: dict[str, object] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result or {}
        self._error = error

    async def read(self, **kwargs: object) -> dict[str, object]:
        del kwargs
        if self._error is not None:
            raise self._error
        return self._result


def test_invoke_keeps_unicode_readable_and_surrogates_transport_safe(
    tool_ctx: ToolContext,
) -> None:
    result = {"content": "Привет 世界", "path": "recording-\udcff.txt"}
    tool = SysOsReadTool(cast(OSEnvironment, _FakeOSEnvironment(result=result)))

    serialized = tool.invoke(json.dumps({"path": "recording.txt"}), tool_ctx)

    assert "Привет 世界" in serialized
    assert "\\udcff" in serialized
    serialized.encode("utf-8")
    assert json.loads(serialized) == result


def test_invoke_error_keeps_unicode_readable_and_surrogates_transport_safe(
    caplog: pytest.LogCaptureFixture,
    tool_ctx: ToolContext,
) -> None:
    error = RuntimeError("ошибка для recording-\udcff.txt")
    tool = SysOsReadTool(cast(OSEnvironment, _FakeOSEnvironment(error=error)))

    caplog.set_level(logging.CRITICAL + 1, logger="omnigent.tools.builtins.os_env")
    serialized = tool.invoke(json.dumps({"path": "recording.txt"}), tool_ctx)

    assert "ошибка" in serialized
    assert "\\udcff" in serialized
    serialized.encode("utf-8")
    assert json.loads(serialized) == {"error": str(error)}


class _RecordingShellEnvironment:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def shell(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(kwargs)
        return {"stdout": "", "stderr": "", "exit_code": 0}


def test_shell_schema_offers_optional_description() -> None:
    parameters = SysOsShellTool.get_schema()["function"]["parameters"]

    description = parameters["properties"]["description"]
    assert description["type"] == "string"
    # Models fill an optional field when told when it matters.
    assert "whenever the command deletes, overwrites, or publishes" in description["description"]
    assert parameters["required"] == ["command"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "git status"},
        {"command": "git status", "description": "Check the worktree\nrm -rf /"},
    ],
    ids=["without-description", "with-description"],
)
def test_shell_runs_only_the_command(tool_ctx: ToolContext, arguments: dict[str, str]) -> None:
    """The description is approval context; it never reaches the shell."""
    os_env = _RecordingShellEnvironment()
    tool = SysOsShellTool(cast(OSEnvironment, os_env))

    result = json.loads(tool.invoke(json.dumps(arguments), tool_ctx))

    assert result["exit_code"] == 0
    assert os_env.calls == [{"command": "git status", "timeout": None}]
