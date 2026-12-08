"""The native app-server must keep draining stderr, regardless of line length."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from omnigent.harnesses.codex_native.app_server import (
    _STDERR_CHUNK_LIMIT,
    CodexNativeAppServer,
)
from omnigent.harnesses.codex_native.bridge import read_certificate_failure


@pytest.fixture
def server(tmp_path: Path) -> CodexNativeAppServer:
    return CodexNativeAppServer(
        codex_path=sys.executable,
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        env={},
        config_overrides=[],
        cwd=tmp_path,
        bridge_dir=tmp_path,
        recent_stderr=[],
    )


@pytest.mark.parametrize("terminated_line", [True, False])
async def test_stderr_draining_keeps_child_responsive(
    server: CodexNativeAppServer, terminated_line: bool
) -> None:
    """Oversized stderr must not block a live child's readiness response."""
    child = """
import sys

sys.stderr.buffer.write(b'x' * (1024 * 1024))
if sys.argv[1] == 'terminated':
    sys.stderr.buffer.write(b'\\n')
sys.stderr.buffer.flush()
print('ready', flush=True)
sys.stdin.readline()
if sys.argv[1] != 'terminated':
    sys.stderr.buffer.write(b'\\n')
sys.stderr.buffer.write(b'followup diagnostic\\nEOF fragment')
sys.stderr.buffer.flush()
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child,
        "terminated" if terminated_line else "unterminated",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    server.proc = proc
    reader = asyncio.create_task(server._stderr_loop())
    assert proc.stdout is not None and proc.stdin is not None
    try:
        # Keep the default StreamReader limit. The old readline() drain dies
        # at 64 KiB, leaving the child blocked on stderr before this response.
        assert await asyncio.wait_for(proc.stdout.readline(), 5) == b"ready\n"
        assert proc.returncode is None
        assert not reader.done()
        proc.stdin.write(b"stop\n")
        await proc.stdin.drain()
        await asyncio.wait_for(reader, 5)
        assert await asyncio.wait_for(proc.wait(), 5) == 0
        assert server.recent_stderr == [
            "x" * _STDERR_CHUNK_LIMIT + "...[truncated]",
            "followup diagnostic",
            "EOF fragment",
        ]
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        # Drain even on failure so a paused stderr transport cannot strand wait().
        await asyncio.wait_for(proc.communicate(), 5)


async def test_stderr_preserves_lines_and_unicode_with_a_bounded_tail(
    server: CodexNativeAppServer,
) -> None:
    """Chunk boundaries preserve UTF-8 and line boundaries without retaining a flood."""
    stderr = asyncio.StreamReader()
    server.proc = cast(asyncio.subprocess.Process, SimpleNamespace(stderr=stderr))
    ordinary = "".join(f"line {i}\n" for i in range(30))
    # The multibyte character crosses an 8192-byte read boundary.
    unicode_line = "u" * (8191 - len(ordinary)) + "€"
    stderr.feed_data(
        ordinary.encode() + unicode_line.encode() + b"\r\n\n" + b"z" * (2 * _STDERR_CHUNK_LIMIT)
    )
    stderr.feed_eof()

    await server._stderr_loop()

    assert server.recent_stderr == [
        *(f"line {i}" for i in range(13, 30)),
        unicode_line,
        "",
        "z" * _STDERR_CHUNK_LIMIT + "...[truncated]",
    ]


async def test_stderr_read_failure_is_logged_immediately(
    server: CodexNativeAppServer, caplog: pytest.LogCaptureFixture
) -> None:
    stderr = asyncio.StreamReader()
    stderr.set_exception(OSError("stderr pipe failed"))
    server.proc = cast(asyncio.subprocess.Process, SimpleNamespace(stderr=stderr))

    with caplog.at_level(logging.ERROR), pytest.raises(OSError, match="stderr pipe failed"):
        await server._stderr_loop()

    assert "Codex app-server stderr drain failed" in caplog.text


async def test_stderr_cancellation_is_not_logged_as_a_failure(
    server: CodexNativeAppServer, caplog: pytest.LogCaptureFixture
) -> None:
    stderr = asyncio.StreamReader()
    server.proc = cast(asyncio.subprocess.Process, SimpleNamespace(stderr=stderr))
    reader = asyncio.create_task(server._stderr_loop())
    await asyncio.sleep(0)
    reader.cancel()

    with pytest.raises(asyncio.CancelledError):
        await reader

    assert "Codex app-server stderr drain failed" not in caplog.text


async def test_stderr_certificate_failure_is_recorded_for_the_forwarder(
    server: CodexNativeAppServer, tmp_path: Path
) -> None:
    """A launcher's certificate-expiry line is kept and mirrored into the bridge."""
    child = """
import sys

sys.stderr.write(
    "WARNING: proceeding, even though we could not create PATH aliases\\n"
    "Failed to fetch safe flags from proxy: [SSL: SSLV3_ALERT_CERTIFICATE_EXPIRED] "
    "ssl/tls alert certificate expired (_ssl.c:2580)\\n"
    "Missing/Expired Certificate\\n"
)
sys.stderr.flush()
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", child, stderr=asyncio.subprocess.PIPE
    )
    server.proc = proc
    await asyncio.wait_for(server._stderr_loop(), 5)
    await asyncio.wait_for(proc.wait(), 5)

    assert server.certificate_failure is not None
    assert server.certificate_failure.expired is True
    assert "SSLV3_ALERT_CERTIFICATE_EXPIRED" in server.certificate_failure.evidence
    assert read_certificate_failure(tmp_path) == server.certificate_failure


@pytest.mark.parametrize(
    ("line", "recorded"),
    [
        (
            "2026-10-16T12:00:00.000000Z  WARN codex_mcp::rmcp_client: failed to connect MCP "
            "server `docs`: error sending request: invalid peer certificate: Expired",
            False,
        ),
        (
            "2026-10-16T12:00:00.000000Z ERROR codex_core::client: error sending request for url "
            "(https://model.example/v1/responses): invalid peer certificate: Expired",
            True,
        ),
    ],
    ids=["mcp-client", "model-client"],
)
@pytest.mark.parametrize("core_hardening", [False, True], ids=["off", "on"])
async def test_stderr_certificate_failure_is_recorded_only_for_the_model_client(
    server: CodexNativeAppServer,
    tmp_path: Path,
    line: str,
    recorded: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    core_hardening: bool,
) -> None:
    """An MCP server's expired certificate must not be mirrored as a model-egress failure."""
    flag = "core_hardening" if core_hardening else "-core_hardening"
    monkeypatch.setenv("OMNIGENT_FEATURES", f"gadgets,{flag}")
    stderr = asyncio.StreamReader()
    # Ordinary MCP diagnostics must not re-resolve the flag for each line.
    prefix = "INFO codex_rmcp_client::stdio_server_launcher: MCP server stderr: ready\n"
    stderr.feed_data((prefix * 5 + f"{line}\n").encode())
    stderr.feed_eof()
    server.proc = cast(asyncio.subprocess.Process, SimpleNamespace(stderr=stderr, pid=4242))
    await asyncio.wait_for(server._stderr_loop(), 5)

    assert (server.certificate_failure is not None) is recorded
    assert (read_certificate_failure(tmp_path) is not None) is recorded
    assert (
        sum(
            record.name == "omnigent.server.feature_flags"
            and "gadgets has been retired" in record.getMessage()
            for record in caplog.records
        )
        == 1
    )
