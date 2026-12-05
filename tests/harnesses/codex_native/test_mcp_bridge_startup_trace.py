"""The bridge traces startup without exporting MCP requests or responses."""

from __future__ import annotations

import builtins
import io
import json
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.harnesses.codex_native import mcp_bridge
from omnigent.harnesses.codex_native.bridge import codex_mcp_config_overrides
from omnigent.native.mcp_startup_trace import McpStartupTrace
from omnigent.process_logging import HARNESS_STDERR_ENABLED_ENV_VAR


@pytest.fixture
def startup_trace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> McpStartupTrace:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    tracer = McpStartupTrace()
    monkeypatch.setattr(mcp_bridge, "trace", tracer)
    monkeypatch.setattr(bridge, "_startup_trace", tracer)
    return tracer


@pytest.mark.parametrize("setting", [None, "0", "false", "1", "true"])
def test_entry_point_traces_only_enabled_phases_without_payloads(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    startup_trace: McpStartupTrace,
    setting: str | None,
) -> None:
    if setting is None:
        monkeypatch.delenv(HARNESS_STDERR_ENABLED_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, setting)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "bridge.json").write_text(json.dumps({"token": "private-token"}))
    (bridge_dir / "tool_relay.json").write_text(
        json.dumps({"tools": [{"name": "private-tool", "description": "private-description"}]})
    )
    monkeypatch.setattr(bridge, "_start_http_ingress", Mock(return_value=Mock()))
    responses = []
    monkeypatch.setattr(
        bridge, "_write_jsonrpc", lambda response, *a, **kw: responses.append(response)
    )

    stdio_loop = bridge._stdio_jsonrpc_loop

    def request_thread(
        *, target: Callable[..., None], args: tuple[object, ...], **kwargs: object
    ) -> Mock:
        return Mock(start=lambda: target(*args))

    def serve_requests(stdout_lock: threading.Lock, path: Path) -> None:
        requests = "".join(
            json.dumps(
                {
                    "id": "private-request-id",
                    "method": method,
                    "params": {"private-argument": "private-value"},
                }
            )
            + "\n"
            for method in ("initialize", "tools/list", "tools/list")
        )
        with monkeypatch.context() as dispatch_patch:
            dispatch_patch.setattr(bridge.sys, "stdin", Mock(buffer=io.BytesIO(requests.encode())))
            original_thread = threading.Thread
            dispatch_patch.setattr(bridge, "_McpRequestThread", request_thread)
            assert threading.Thread is original_thread
            stdio_loop(stdout_lock, path)

    monkeypatch.setattr(bridge, "_stdio_jsonrpc_loop", serve_requests)
    mcp_bridge.main(["serve-mcp", "--bridge-dir", str(bridge_dir)])
    assert responses[1]["result"]["tools"][0]["name"] == "private-tool"
    prefix = f"mcp_servers.omnigent.env.{HARNESS_STDERR_ENABLED_ENV_VAR}="
    configured = next(
        value.removeprefix(prefix)
        for value in codex_mcp_config_overrides(bridge_dir)
        if value.startswith(prefix)
    )
    enabled = setting in {"1", "true"}
    assert json.loads(configured) == str(int(enabled))
    captured = capsys.readouterr()
    assert captured.out == ""
    stderr = captured.err
    paths = list((tmp_path / "data").rglob("*.log"))
    if not enabled:
        assert stderr == ""
        assert not (tmp_path / "data").exists()
        return
    assert len(paths) == 1
    assert paths[0].read_text() == stderr
    assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600
    assert [line.split("phase=")[1] for line in stderr.splitlines()] == [
        "process_start",
        "imports_done",
        "configuration_read",
        "initialize_received",
        "initialize_answered",
        "tools_list_received",
        "tools_list_handler_returned",
        "tools_list_served",
        "process_exit",
    ]
    assert "private-" not in stderr
    assert str(bridge_dir) not in stderr
    assert all(f"pid={os.getpid()}" in line for line in stderr.splitlines())


def test_entry_point_records_import_failure_without_error_text(
    monkeypatch: pytest.MonkeyPatch,
    startup_trace: McpStartupTrace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1")
    original_import = builtins.__import__

    def fail_bridge_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "omnigent.harnesses.claude_native.bridge":
            raise ImportError("private-import-error")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_bridge_import)
    with pytest.raises(ImportError, match="private-import-error"):
        mcp_bridge.main([])
    stderr = capsys.readouterr().err
    assert [line.split("phase=")[1] for line in stderr.splitlines()] == [
        "process_start",
        "process_failed",
        "process_exit",
    ]
    assert "private" not in stderr


@pytest.mark.parametrize("failure", [False, True])
def test_first_relay_connection_records_only_attempt_and_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    startup_trace: McpStartupTrace,
    capsys: pytest.CaptureFixture[str],
    failure: bool,
) -> None:
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1")
    (tmp_path / "tool_relay.json").write_text(
        json.dumps(
            {"url": "https://user:private-password@example.invalid", "token": "private-token"}
        )
    )
    response = Mock(status=200, headers={})
    response.read.return_value = b'{"content":[{"type":"text","text":"private-result"}]}'
    opener = Mock()
    opener.return_value.__enter__ = Mock(return_value=response)
    opener.return_value.__exit__ = Mock(return_value=False)
    if failure:
        opener.side_effect = OSError("private-error-with-token")
    monkeypatch.setattr(bridge.request, "urlopen", opener)
    startup_trace.start()
    for _ in range(2):
        bridge._call_relay_tool(tmp_path, "private-tool", {"private-argument": "private-value"})
    stderr = capsys.readouterr().err
    result = "failed" if failure else "succeeded"
    assert [line.split("phase=")[1] for line in stderr.splitlines()] == [
        "process_start",
        "relay_connection_attempt",
        f"relay_connection_{result}",
    ]
    assert "private" not in stderr
    assert "example.invalid" not in stderr


def test_trace_file_failure_preserves_stderr_and_bridge_behavior(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    startup_trace: McpStartupTrace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1")
    (tmp_path / "data").write_text("This blocks directory creation.")
    startup_trace.start()
    assert startup_trace.record("imports_done") is True
    assert startup_trace.record("imports_done") is False
    assert "phase=process_start" in capsys.readouterr().err


def test_stderr_failure_preserves_trace_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    startup_trace: McpStartupTrace,
) -> None:
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1")
    monkeypatch.setattr("sys.stderr", Mock(write=Mock(side_effect=OSError("closed pipe"))))
    startup_trace.start()
    assert "phase=process_start" in next((tmp_path / "data").rglob("*.log")).read_text()


def test_entry_point_records_configuration_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    startup_trace: McpStartupTrace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1")
    with pytest.raises(SystemExit, match="bridge config missing"):
        mcp_bridge.main(["serve-mcp", "--bridge-dir", str(tmp_path / "private-path")])
    stderr = capsys.readouterr().err
    assert [line.split("phase=")[1] for line in stderr.splitlines()] == [
        "process_start",
        "imports_done",
        "process_failed",
        "process_exit",
    ]
    assert "private-path" not in stderr
