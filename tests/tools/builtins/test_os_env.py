"""Tests for UTF-8-safe ``sys_os_*`` tool result serialization."""

from __future__ import annotations

import json
import logging
from typing import cast

import pytest

from omnigent.inner.os_env import OSEnvironment
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.os_env import SysOsReadTool


class _FakeOSEnvironment:
    def __init__(
        self,
        result: dict[str, object] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result or {}
        self._error = error
        self.read_calls: list[dict[str, object]] = []

    async def read(self, **kwargs: object) -> dict[str, object]:
        self.read_calls.append(kwargs)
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


def test_read_asks_for_document_text_and_forwards_the_sheet(tool_ctx: ToolContext) -> None:
    os_env = _FakeOSEnvironment(result={"content": "row\tA"})
    tool = SysOsReadTool(cast(OSEnvironment, os_env))

    tool.invoke(json.dumps({"path": "book.xlsx", "sheet": "Totals"}), tool_ctx)

    assert os_env.read_calls == [
        {
            "path": "book.xlsx",
            "offset": 1,
            "limit": 2_000,
            "documents": True,
            "sheet": "Totals",
        }
    ]
