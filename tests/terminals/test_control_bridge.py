"""
Unit + integration tests for :mod:`omnigent.terminals.control_bridge`.

Covers the pure helpers (``unescape_control_output`` octal round-trip,
``_WindowNameFilter`` escape stripping, ``_hex_send_keys_commands`` chunking)
and an end-to-end drive of
``bridge_tmux_control_to_websocket`` against a real private tmux server via a
fake WebSocket: seed-on-attach, ``%output`` streaming of ``send-keys`` input
without window-name escapes, and the detach close code.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import json
import os
import pty
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.terminal import create_terminal_instance
from omnigent.terminals.control_bridge import (
    _CURSOR_REPLY_WINDOW_S,
    _SEND_KEYS_HEX_BYTES_PER_CALL,
    _client_sizes_window,
    _clipboard_buffer_name,
    _CursorRequestWatch,
    _hex_send_keys_commands,
    _is_terminal_report,
    _read_tmux_buffer,
    _run_tmux_capture,
    _WindowNameFilter,
    bridge_tmux_control_to_websocket,
    unescape_control_output,
)
from omnigent.terminals.query_replies import tmux_answered_queries
from tests._helpers.polling import poll_until_async

_HAS_TMUX = shutil.which("tmux") is not None


def _tmux_supports_bracket_paste_flag() -> bool:
    """tmux exposes ``#{bracket_paste_flag}`` only since 3.7."""
    tmux = shutil.which("tmux")
    if tmux is None:
        return False
    try:
        out = subprocess.run(
            [tmux, "-V"], capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
        # "tmux 3.7b" / "tmux next-3.7" — take the trailing version token and
        # strip any suffix letters.
        version = out.split()[-1].removeprefix("next-")
        major, minor = version.rstrip("abcdefghijklmnopqrstuvwxyz").split(".")[:2]
        return (int(major), int(minor)) >= (3, 7)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return False


_HAS_TMUX_BRACKET_PASTE_FLAG = _tmux_supports_bracket_paste_flag()


def test_unescape_control_output_round_trips_control_bytes() -> None:
    """tmux octal escapes (\\ooo) decode back to raw ESC/CR/LF bytes."""
    assert unescape_control_output(rb"\033[31mRED\033[0m\015\012") == b"\x1b[31mRED\x1b[0m\r\n"
    # A literal backslash is escaped as \134 and must decode back to one byte.
    assert unescape_control_output(rb"a\134b") == b"a\\b"
    # Printable bytes pass through untouched.
    assert unescape_control_output(b"plain text 123") == b"plain text 123"


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        # oh-my-zsh names the window after each command it runs.
        (b"\x1bkecho\x1b\\tmux-256color\r\n", b"\x1b\\tmux-256color\r\n"),
        # Other escapes, OSC strings, and UTF-8 text pass through unchanged.
        (
            "\x1b[31mré\x1b[0m\x1b]7;file://host/tmp\x1b\\\x1b(B".encode(),
            "\x1b[31mré\x1b[0m\x1b]7;file://host/tmp\x1b\\\x1b(B".encode(),
        ),
        # A name ended by another escape keeps that escape.
        (b"\x1bkname\x1b[0mtext", b"\x1b\\\x1b[0mtext"),
        # CAN and SUB end a name and are dropped with it.
        (b"\x1bkone\x18a\x1bktwo\x1ab", b"\x1b\\a\x1b\\b"),
        # An OSC that the name's ESC ended still ends there.
        (b"\x1b]0;T\x1bkname\x1b\\text", b"\x1b]0;T\x1b\\text"),
        # At the end of the stream, a held ESC and an owed ST are flushed,
        # and an unterminated name stays dropped.
        (b"text\x1b", b"text\x1b"),
        (b"\x1bkname\x1b", b"\x1b\\"),
        (b"text\x1bkname", b"text"),
    ],
)
def test_window_name_filter_drops_window_names(stream: bytes, expected: bytes) -> None:
    """Window names are dropped whole, however tmux splits the stream."""
    whole_filter = _WindowNameFilter()
    assert whole_filter.feed(stream) + whole_filter.finish() == expected
    # tmux can end an %output line anywhere, including mid-sequence.
    byte_filter = _WindowNameFilter()
    by_byte = b"".join(byte_filter.feed(stream[i : i + 1]) for i in range(len(stream)))
    assert by_byte + byte_filter.finish() == expected


def test_clipboard_buffer_name_accepts_only_safe_notifications() -> None:
    """Only ordinary tmux copy-buffer names are accepted as command targets."""
    assert _clipboard_buffer_name(b"%paste-buffer-changed buffer0") == "buffer0"
    assert _clipboard_buffer_name(b"%paste-buffer-changed named-buffer.1") == "named-buffer.1"
    assert _clipboard_buffer_name(b"%paste-buffer-changed bad name") is None
    assert _clipboard_buffer_name(b"%paste-buffer-changed ../bad") is None
    assert _clipboard_buffer_name(b"%output %0 text") is None


@pytest.mark.asyncio
async def test_tmux_buffer_read_cancellation_reaps_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling an in-flight clipboard read kills and awaits its tmux child."""

    class _BlockedProcess:
        def __init__(self) -> None:
            self.stdout = asyncio.StreamReader()
            self.returncode: int | None = None
            self.killed = False

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self.stdout.feed_eof()

        async def wait(self) -> int:
            while self.returncode is None:
                await asyncio.sleep(0)
            return self.returncode

    proc = _BlockedProcess()

    async def _spawn(*_args: object, **_kwargs: object) -> _BlockedProcess:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    task = asyncio.create_task(_read_tmux_buffer("tmux", "socket", "buffer0"))
    await asyncio.sleep(0)
    assert task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed is True
    assert proc.returncode == -9


@pytest.mark.parametrize(
    ("data", "is_report"),
    [
        (b"\x1b[I", True),
        (b"\x1b[O", True),
        (b"\x1b[?1;2c", True),
        (b"\x1b[>0;276;0c", True),
        (b"\x1b[0n", True),
        (b"\x1b[24;80R", True),
        (b"\x1b[1;80R", True),
        (b"\x1b[?2026;2$y", True),
        (b"\x1b[8;40;160t", True),
        (b"\x1bP1$r0m\x1b\\", True),
        (b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\", True),
        (b"\x1b]10;rgb:ffff/ffff/ffff\x07", True),
        (b"\x1b]11;rgb:0000/0000/0000\x1b\\\x1b[?1;2c", True),
        (b"x", False),
        (b"\r", False),
        (b"\x1b[A", False),
        (b"\x1b[Z", False),
        (b"\x1b[15~", False),
        (b"\x1b[<0;10;5M", False),
        (b"\x1b[200~text\x1b[201~", False),
        (b"\x1b]", False),
        (b"\x1b[?1;2cx", False),
        (b"\x1b[1;2R", False),
        (b"\x1b[1;5R", False),
    ],
)
def test_terminal_reports_are_not_typing(data: bytes, is_report: bool) -> None:
    """Replies xterm.js sends on its own are told apart from keys, mouse and paste."""
    assert _is_terminal_report(data, cursor_reply_expected=False) is is_report


def test_row_one_cursor_report_answers_a_pending_cursor_request() -> None:
    """A modified F3 key's bytes are a report while the pane awaits a cursor report."""
    assert _is_terminal_report(b"\x1b[1;2R", cursor_reply_expected=True)


@pytest.mark.parametrize(
    ("chunks", "requested"),
    [
        ([b"\x1b[6n"], True),
        ([b"prompt\x1b[", b"6n"], True),
        ([b"\x1b", b"[", b"6", b"n"], True),
        ([b"\x1b[6", b"x", b"n"], False),
        ([b"\x1b[16n"], False),
        ([b"\x1b[?6n"], False),
    ],
)
def test_cursor_request_watch_spots_requests_split_across_output(
    chunks: list[bytes], requested: bool
) -> None:
    """tmux can split a cursor position request between ``%output`` lines."""
    watch = _CursorRequestWatch()
    for chunk in chunks:
        watch.feed(chunk)
    assert watch.reply_expected() is requested


def test_cursor_request_watch_expects_a_reply_only_for_a_while(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A browser that leaves the answer to tmux never replies, so the wait ends."""
    now = 1000.0
    monkeypatch.setattr("omnigent.terminals.control_bridge._monotonic", lambda: now)
    watch = _CursorRequestWatch()
    watch.feed(b"\x1b[6n")
    now += _CURSOR_REPLY_WINDOW_S
    assert watch.reply_expected()
    now += 0.1
    assert not watch.reply_expected()


def test_hex_send_keys_commands_encodes_and_chunks() -> None:
    """Input bytes become space-separated hex, split under the per-call cap."""
    cmds = _hex_send_keys_commands("main", b"\x1b[A")
    assert cmds == [b"send-keys -t main -H 1b 5b 41\n"]

    big = b"\x00" * (_SEND_KEYS_HEX_BYTES_PER_CALL + 5)
    cmds = _hex_send_keys_commands("main", big)
    assert len(cmds) == 2
    # First chunk carries exactly the cap's worth of "00" tokens.
    assert cmds[0].count(b"00") == _SEND_KEYS_HEX_BYTES_PER_CALL
    assert cmds[1].count(b"00") == 5


class _FakeWebSocket:
    """Minimal WebSocket stand-in driving bridge_tmux_control_to_websocket.

    Records outbound binary frames, feeds a scripted sequence of inbound
    messages, and captures the close code.
    """

    def __init__(self, inbound: list[dict[str, object]], send_delay_s: float = 0.0) -> None:
        self._inbound = list(inbound)
        self.sent: list[bytes] = []
        self.sent_text: list[str] = []
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._recv_gate = asyncio.Event()
        # Per-send delay simulates a real network so a burst backlogs behind the
        # send — the condition under which the forwarder coalesces.
        self._send_delay_s = send_delay_s

    async def send_bytes(self, data: bytes) -> None:
        if self._send_delay_s:
            await asyncio.sleep(self._send_delay_s)
        self.sent.append(data)

    async def send_text(self, data: str) -> None:
        if self._send_delay_s:
            await asyncio.sleep(self._send_delay_s)
        self.sent_text.append(data)

    @property
    def clipboard_messages(self) -> list[str]:
        """Clipboard frames, skipping the list of tmux-answered queries sent first."""
        return [
            message
            for message in self.sent_text
            if json.loads(message).get("type") == "clipboard-write"
        ]

    async def receive(self) -> dict[str, object]:
        if self._inbound:
            return self._inbound.pop(0)
        # Block forever once scripted input is exhausted so the bridge's other
        # task (control→ws) decides when the attach ends.
        await self._recv_gate.wait()
        return {"type": "websocket.disconnect"}

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code
        self.close_reason = reason


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 7, 8192, 256 * 1024])
@pytest.mark.parametrize(
    "ending",
    [b"%output %0 unfinished", b"%exit\n%output %0 ignored\n"],
    ids=["eof", "exit"],
)
async def test_control_bridge_scans_fragmented_lines_once(
    monkeypatch: pytest.MonkeyPatch, chunk_size: int, ending: bytes
) -> None:
    """Fragmented records stay byte-exact and scan no more than the wire bytes."""
    scanned_bytes = 0

    class _CountedBytes(bytes):
        # Keep counting across concatenation and splitting of unfinished lines.
        def __add__(self, other: bytes) -> _CountedBytes:
            return _CountedBytes(super().__add__(other))

        def __radd__(self, other: bytes) -> _CountedBytes:
            return _CountedBytes(other + bytes(self))

        def split(self, sep: bytes | None = None, maxsplit: int = -1) -> list[bytes]:
            nonlocal scanned_bytes
            if sep == b"\n":
                scanned_bytes += len(self)
            return [_CountedBytes(part) for part in super().split(sep, maxsplit)]

    payload = b"X" * 8195
    protocol = (
        b"%begin 0 0 0\r\n\n%output %0 first\\015\\012\r\n%output %0 "
        + payload
        + b"\\033[31mred\\033[0m\r\n%output %0 last\\033\n"
        + ending
    )
    chunks = [
        _CountedBytes(protocol[start : start + chunk_size])
        for start in range(0, len(protocol), chunk_size)
    ]
    # Script tmux's I/O so record fragmentation does not depend on the installed tmux.
    proc = SimpleNamespace(
        stdin=SimpleNamespace(is_closing=lambda: True),
        stdout=SimpleNamespace(read=AsyncMock(side_effect=[*chunks, b""])),
        returncode=0,
        terminate=lambda: None,
        wait=AsyncMock(return_value=0),
    )
    module = "omnigent.terminals.control_bridge"
    monkeypatch.setattr(f"{module}.shutil.which", lambda _: "tmux")
    monkeypatch.setattr(f"{module}.tmux_answered_queries", AsyncMock(return_value=None))
    monkeypatch.setattr(f"{module}._run_tmux_capture", AsyncMock(return_value=None))
    monkeypatch.setattr(f"{module}._check_pane_dead_definitive", AsyncMock(return_value=False))
    monkeypatch.setattr(f"{module}._client_sizes_window", AsyncMock(return_value=False))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    ws = _FakeWebSocket(inbound=[])

    await bridge_tmux_control_to_websocket(
        ws, socket_path="tmux.sock", tmux_target="main", read_only=False
    )

    assert b"".join(ws.sent) == b"first\r\n" + payload + b"\x1b[31mred\x1b[0mlast\x1b"
    assert scanned_bytes <= len(protocol)
    assert ws.close_code == 4405


async def _new_private_tmux(inner: str) -> tuple[Path, str]:
    """Create a private single-pane tmux server like terminal.py:launch."""
    tmux = shutil.which("tmux")
    assert tmux
    tmpdir = Path(tempfile.mkdtemp(prefix="cc-test-"))
    sock = tmpdir / "tmux.sock"
    proc = await asyncio.create_subprocess_exec(
        tmux,
        "-S",
        str(sock),
        "-f",
        os.devnull,
        "set-option",
        "-g",
        "history-limit",
        "10000",
        ";",
        "new-session",
        "-d",
        "-s",
        "main",
        "-x",
        "80",
        "-y",
        "24",
        inner,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return sock, "main"


async def _kill_tmux(sock: Path) -> None:
    tmux = shutil.which("tmux")
    if tmux is None:
        return
    with contextlib.suppress(Exception):
        proc = await asyncio.create_subprocess_exec(
            tmux,
            "-S",
            str(sock),
            "kill-server",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
    shutil.rmtree(sock.parent, ignore_errors=True)


async def _capture_when(
    sock: Path, target: str, ready: Callable[[bytes], bool], timeout_s: float = 15
) -> bytes:
    """Capture the pane until *ready* accepts it; the shell writes on its own schedule."""
    from omnigent.terminals.control_bridge import _run_tmux_capture

    seed = b""
    async with asyncio.timeout(timeout_s):
        while not ready(seed):
            await asyncio.sleep(0.05)
            seed = await _run_tmux_capture(str(sock), target) or b""
    return seed


async def _kill_and_join(sock: Path, task: asyncio.Task[None]) -> None:
    """Kill the tmux server and wind the bridge task down cleanly.

    Killing the server closes the control client's stdout, so the bridge
    exits on its own; we wait a bounded time, then cancel as a fallback and
    await the cancellation propagating. Shared teardown for the end-to-end
    tests so each doesn't repeat the kill/join dance.

    :param sock: tmux socket whose server to kill.
    :param task: The running ``bridge_tmux_control_to_websocket`` task.
    """
    await _kill_tmux(sock)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(task, timeout=5)
    if not task.done():
        task.cancel()
        # ``await`` blocks until the cancelled task finishes unwinding — the
        # return value is discarded but the wait is the point.
        with contextlib.suppress(asyncio.CancelledError):
            await task


class _DisconnectedOnCloseWebSocket(_FakeWebSocket):
    """A client that vanished: every ``close()`` raises like starlette does.

    Starlette turns uvicorn's ``ClientDisconnected`` (an ``OSError``) into
    ``WebSocketDisconnect(1006)``, so the bridge's close attempt raises rather
    than returning.
    """

    def __init__(self, inbound: list[dict[str, object]] | None = None) -> None:
        super().__init__(inbound=inbound or [])
        self.close_attempts = 0

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_attempts += 1
        raise WebSocketDisconnect(code=1006)


@pytest.mark.asyncio
async def test_close_after_client_disconnect_does_not_escape_early_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gone client must not turn the tmux-missing bail-out into an ASGI error."""
    monkeypatch.setattr("omnigent.terminals.control_bridge.shutil.which", lambda _: None)
    ws = _DisconnectedOnCloseWebSocket()

    # Must return normally: an escaping WebSocketDisconnect reaches uvicorn as
    # "Exception in ASGI application" and marks the whole session errored.
    await bridge_tmux_control_to_websocket(
        ws, socket_path="/nonexistent/tmux.sock", tmux_target="main", read_only=False
    )

    assert ws.close_attempts == 1, "the bridge never tried to close the socket"


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_close_after_client_disconnect_does_not_escape_teardown() -> None:
    """The teardown close is best-effort when the browser already went away."""
    sock, target = await _new_private_tmux("cat")
    ws = _DisconnectedOnCloseWebSocket()

    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    await asyncio.sleep(0.6)
    # Killing the server ends the control client, so the bridge runs its
    # ``finally`` teardown — which closes the (already gone) websocket.
    await _kill_tmux(sock)

    # The task must complete, not fail: teardown swallows the disconnect.
    await asyncio.wait_for(task, timeout=5)
    assert task.exception() is None
    assert ws.close_attempts >= 1, "teardown never attempted a close"


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_outer_cancellation_joins_child_tasks() -> None:
    """Cancelling the route cannot leave bridge reader/sender tasks detached."""
    tmux = shutil.which("tmux")
    assert tmux
    sock, target = await _new_private_tmux("sleep 30")
    other_client: asyncio.subprocess.Process | None = None
    ws = _FakeWebSocket(inbound=[])

    async def _size_task_waiting() -> bool:
        pending = {pending.get_name() for pending in asyncio.all_tasks() if not pending.done()}
        return "tmux-control-size" in pending

    try:
        # Another attached client keeps this owner's size task waiting.
        other_client = await asyncio.create_subprocess_exec(
            *(tmux, "-S", str(sock), "-C", "attach", "-t", target),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
        )
        await _wait_for(lambda: _client_widths(sock), [80])
        task = asyncio.create_task(
            bridge_tmux_control_to_websocket(
                ws, socket_path=str(sock), tmux_target=target, read_only=False
            )
        )
        await _wait_for(_size_task_waiting, True)
        assert task.cancel()
        [task_result] = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(task_result, asyncio.CancelledError)
        await asyncio.sleep(0)
        names = {pending.get_name() for pending in asyncio.all_tasks() if not pending.done()}
        assert not names.intersection(
            {
                "tmux-control-read",
                "tmux-control-forward",
                "tmux-control-clipboard",
                "tmux-ws-to-control",
                "tmux-control-size",
            }
        )
    finally:
        await _kill_tmux(sock)
        if other_client is not None:
            with contextlib.suppress(ProcessLookupError):
                other_client.kill()
            await other_client.wait()


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_streams_large_output_burst() -> None:
    """A large post-attach output burst streams through intact, no reader crash.

    The raw-``read()`` reader (not ``readline()``) has no per-line length cap,
    so a big burst can't raise ``LimitOverrunError`` and kill the reader. Assert
    a ~200 KiB live burst reaches the browser fully rather than dropping the
    connection.
    """
    # Hold the pane quiet for 1s, THEN emit ~200 KiB in one burst — so the
    # payload arrives as live post-attach %output (the readline path), not via
    # the capture-pane seed.
    payload_len = 200_000
    sock, target = await _new_private_tmux(
        f'python3 -c \'import sys,time; time.sleep(1.0); sys.stdout.write("X"*{payload_len}); '
        "sys.stdout.flush(); time.sleep(30)'"
    )
    # Attach while the pane is still quiet (before the burst fires).
    await asyncio.sleep(0.2)

    ws = _FakeWebSocket(inbound=[])

    async def _run() -> None:
        await bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )

    task = asyncio.create_task(_run())
    # Wait past the burst so the big %output line is read and forwarded.
    await asyncio.sleep(2.0)

    # The reader must still be alive and the large payload must have reached the
    # browser via the live stream.
    total_x = sum(frame.count(b"X") for frame in ws.sent)
    assert total_x >= payload_len, (
        f"large output truncated/dropped: got {total_x} X bytes of {payload_len}"
    )

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_coalesces_burst_when_send_lags() -> None:
    """A burst behind a slow send collapses into far fewer, larger frames.

    tmux firehoses ``%output`` as many small per-line writes; when the browser
    send can't keep pace a backlog forms, and the forwarder merges it into large
    ``send_bytes`` instead of thousands of tiny ones. Assert on the *average
    frame size* rather than an absolute frame count: the count is scheduling-
    dependent (how much backlog accrues between drains varies with load), but a
    coalesced frame is always many times a single ``%output`` line (~1 KB),
    which is the timing-robust signal that merging happened at all.
    """
    payload_len = 500_000
    sock, target = await _new_private_tmux(
        f'python3 -c \'import sys,time; time.sleep(1.0); sys.stdout.write("X"*{payload_len}); '
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.2)

    # A per-frame send delay makes the browser lag tmux's firehose so a backlog
    # forms; 5 ms is generous enough that a backlog reliably accrues even under
    # a loaded CI runner (where a 1 ms delay can keep pace and defeat merging).
    ws = _FakeWebSocket(inbound=[], send_delay_s=0.005)
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    # Allow ample time for the full burst to drain through the slow send.
    await asyncio.sleep(8.0)

    burst_frames = [f for f in ws.sent if b"X" in f]
    total_x = sum(f.count(b"X") for f in ws.sent)
    assert total_x >= payload_len, f"burst truncated: got {total_x} X bytes of {payload_len}"
    # Coalesced frames are far larger than a single ``%output`` line (~1 KB).
    # Require a comfortably-above-per-line average — proves merging without
    # depending on the exact (scheduling-dependent) frame count. Without
    # coalescing this average would be ~1 KB; merged it is many KB.
    avg_frame = total_x / max(1, len(burst_frames))
    assert avg_frame > 4000, (
        f"expected coalesced frames (avg > 4 KB), got avg {avg_frame:.0f}B over "
        f"{len(burst_frames)} frames — forwarder is not merging the backlog"
    )

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_burst_then_exit_delivers_full_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A burst-then-exit program's tail isn't dropped when %exit races the drain.

    The reader and forwarder are separate tasks; shutdown keys on the reader.
    When a program dumps a big burst and exits immediately (``cat bigfile``,
    build output), ``%exit`` arrives while the slow browser send is still
    draining the queued backlog. The bridge must let the forwarder finish
    draining the sentinel-terminated queue before teardown, or the tail is
    silently lost. Hold browser sends until the reader ends and assert the
    FULL payload still reaches the browser.
    """
    payload_len = 2_000_000
    payload_read = asyncio.Event()
    reader_done = asyncio.Event()
    forward_done = asyncio.Event()
    decoded_y = 0

    def _record_output(value: bytes) -> bytes:
        nonlocal decoded_y
        data = unescape_control_output(value)
        decoded_y += data.count(b"Y")
        if decoded_y == payload_len:
            payload_read.set()
        return data

    monkeypatch.setattr(
        "omnigent.terminals.control_bridge.unescape_control_output", _record_output
    )

    class _GatedWebSocket(_FakeWebSocket):
        async def receive(self) -> dict[str, object]:
            if len(self._inbound) == 1:
                # tmux can discard its own pending output when a pane exits.
                # Exit only after the bridge has queued the complete burst.
                await payload_read.wait()
            return await super().receive()

        async def send_bytes(self, data: bytes) -> None:
            if b"Y" in data:
                # Keep the full burst backlogged until the reader exits.
                await reader_done.wait()
            await super().send_bytes(data)

    sock, target = await _new_private_tmux(
        # Browser input starts the burst after attach, then permits pane exit.
        f'python3 -c \'import sys; sys.stdin.readline(); sys.stdout.write("Y"*{payload_len}); '
        "sys.stdout.flush(); sys.stdin.readline()'"
    )
    ws = _GatedWebSocket(
        inbound=[
            {"type": "websocket.receive", "bytes": b"\r"},
            {"type": "websocket.receive", "bytes": b"\r"},
        ],
        send_delay_s=0.005,
    )
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws,
            socket_path=str(sock),
            tmux_target=target,
            read_only=False,
            reader_done=reader_done,
            forward_done=forward_done,
        )
    )
    try:
        await asyncio.wait_for(reader_done.wait(), timeout=20.0)
        await asyncio.wait_for(forward_done.wait(), timeout=20.0)

        total_y = sum(f.count(b"Y") for f in ws.sent)
        assert total_y == payload_len, (
            f"burst-then-exit dropped the tail: got {total_y} Y bytes of {payload_len} "
            "— forwarder was cancelled before draining the queued backlog"
        )
    finally:
        await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_seeds_streams_and_detaches() -> None:
    """End-to-end: seed the pre-attach screen, stream typed input, detach clean.

    The pane answers the input with an ``ESC k`` window name, which tmux
    streams raw; the browser must get the text after it but not the name.
    """
    # The first printf lands before attach so it can only reach the browser via
    # the capture-pane seed. The tty echoes the typed input (→ %output), then
    # the reply starts with the window name oh-my-zsh sets before a command.
    sock, target = await _new_private_tmux(
        "printf 'SEEDED-LINE\\n'; read -r line; "
        "printf '\\033kWINDOW-NAME\\033\\\\after-name\\n'; cat"
    )
    await asyncio.sleep(0.3)  # let the printf render before we attach

    ws = _FakeWebSocket(
        inbound=[
            {"type": "websocket.receive", "text": '{"type":"resize","cols":100,"rows":30}'},
            {"type": "websocket.receive", "bytes": b"typed-input\r"},
        ]
    )

    async def _run() -> None:
        await bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )

    task = asyncio.create_task(_run())
    # The reply follows the seed, the resize, and the echoed input.
    await poll_until_async(lambda: b"after-name" in b"".join(ws.sent), timeout_s=10)

    joined = b"".join(ws.sent)
    assert b"SEEDED-LINE" in joined, "seed-on-attach did not paint pre-attach screen"
    assert b"typed-input" in joined, "send-keys input was not echoed via %output"
    assert b"WINDOW-NAME" not in joined, "the pane's window name reached the browser as text"

    # The seed frame must not carry bare-LF row separators: capture-pane -p
    # joins rows with a lone \n, which would staircase the whole screen to the
    # right in xterm. The bridge rewrites them to CRLF and prepends home+clear.
    seed_frame = ws.sent[0]
    assert seed_frame.startswith(b"\x1b[H\x1b[2J"), "seed did not start with home+clear"
    assert b"\n" not in seed_frame.replace(b"\r\n", b""), (
        "seed frame contains a bare LF — rows will staircase in xterm"
    )

    # Kill the server → the control client's stdout closes → bridge exits.
    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_lists_tmux_answers_before_any_pane_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browser learns which queries tmux answers before a query can reach it.

    The probe also finishes before the screen capture, so a slow first probe
    can't leave pane output between the capture and the attach.
    """
    sock, target = await _new_private_tmux("printf 'SEEDED-LINE\\n'; cat")
    await asyncio.sleep(0.3)

    steps: list[str] = []

    async def _probe(tmux: str, client_env: dict[str, str]) -> frozenset[str] | None:
        steps.append("probe")
        answers = await tmux_answered_queries(tmux, client_env)
        steps.append("probed")
        return answers

    async def _capture(socket_path: str, tmux_target: str) -> bytes | None:
        steps.append("capture")
        return await _run_tmux_capture(socket_path, tmux_target)

    monkeypatch.setattr("omnigent.terminals.control_bridge.tmux_answered_queries", _probe)
    monkeypatch.setattr("omnigent.terminals.control_bridge._run_tmux_capture", _capture)
    frames: list[str | bytes] = []

    class _OrderedWebSocket(_FakeWebSocket):
        async def send_bytes(self, data: bytes) -> None:
            frames.append(data)
            await super().send_bytes(data)

        async def send_text(self, data: str) -> None:
            frames.append(data)
            await super().send_text(data)

    ws = _OrderedWebSocket(inbound=[])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    await poll_until_async(
        lambda: b"SEEDED-LINE" in b"".join(frame for frame in frames if isinstance(frame, bytes)),
        timeout_s=10,
    )

    first = frames[0]
    assert isinstance(first, str), f"pane output reached the browser first: {first!r}"
    message = json.loads(first)
    assert message["type"] == "tmux-replies"
    assert {"da1", "dsr:6"} <= set(message["queries"])
    assert steps[:3] == ["probe", "probed", "capture"]

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_restores_cursor_position() -> None:
    """The seed ends with a CUP escape putting the cursor where the app left it.

    capture-pane records only cell contents, not the cursor, so the seed must
    reposition it explicitly or the browser cursor sits at the end of the
    seeded text instead of inside the app's prompt.
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    # Park the cursor at row 9, col 8 (1-based) and hold the pane open.
    sock, target = await _new_private_tmux(
        'python3 -c \'import sys,time; sys.stdout.write("a\\r\\nb\\r\\n\\x1b[9;8H"); '
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.4)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        # tmux reports 0-based cursor_x=7, cursor_y=8 → CUP is 1-based [9;8H.
        assert b"\x1b[9;8H" in seed, f"cursor CUP escape missing from seed: {seed[-24:]!r}"
        # Visible cursor → show-cursor tail.
        assert seed.endswith(b"\x1b[?25h"), f"seed did not end with show-cursor: {seed[-12:]!r}"
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_full_height_pane_does_not_scroll_or_shift_cursor() -> None:
    """A full-height pane seed must render row1 at top and the cursor in place.

    capture-pane -p emits a trailing LF after the final row; writing it on a
    full-height pane scrolls the whole screen up one line (the "extra line"
    off-by-one) and shifts the restored cursor. Render the seed through a real
    VT emulator (pyte) and assert no scroll + exact cursor position.
    """
    import pyte

    from omnigent.terminals.control_bridge import _run_tmux_capture

    # Fill all 24 rows (row1..row24) and park the cursor at row24 col6.
    sock, target = await _new_private_tmux(
        "python3 -c 'import sys,time\n"
        'sys.stdout.write("\\x1b[?1049h")\n'
        'for r in range(1,25): sys.stdout.write(f"\\x1b[{r};1Hrow{r}")\n'
        'sys.stdout.write("\\x1b[24;6H")\n'
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.4)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        screen = pyte.Screen(80, 24)
        stream = pyte.ByteStream(screen)
        stream.feed(seed)
        display = screen.display
        # No scroll-up: the top row is still row1, the bottom is row24.
        assert display[0].startswith("row1"), f"top row scrolled off: {display[0]!r}"
        assert display[23].startswith("row24"), f"bottom row wrong: {display[23]!r}"
        # Cursor restored to the app's position (0-based (23, 5) for [24;6H).
        assert (screen.cursor.y, screen.cursor.x) == (23, 5), (
            f"cursor off: got ({screen.cursor.y}, {screen.cursor.x}), expected (23, 5)"
        )
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_recovers_primary_screen_scrollback() -> None:
    """On the primary screen the seed captures full history, not just the screen."""
    sock, target = await _new_private_tmux("bash --norc")
    # Type only once bash shows its prompt.
    await _capture_when(sock, target, lambda seed: b"$" in seed or b"#" in seed)
    tmux = shutil.which("tmux")
    assert tmux
    # Emit 100 history lines — far more than the 24-row visible screen.
    proc = await asyncio.create_subprocess_exec(
        tmux,
        "-S",
        str(sock),
        "send-keys",
        "-t",
        target,
        "-l",
        "for i in $(seq 1 100); do echo hist-$i; done",
    )
    await proc.communicate()
    proc = await asyncio.create_subprocess_exec(
        tmux, "-S", str(sock), "send-keys", "-t", target, "Enter"
    )
    await proc.communicate()
    try:
        seed = await _capture_when(sock, target, lambda seed: b"hist-100" in seed)
        # Full history recovered (a visible-only capture would show ~23 lines).
        assert seed.count(b"hist-") >= 100, (
            f"scrollback not recovered: only {seed.count(b'hist-')} history lines"
        )
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_alternate_screen_does_not_leak_primary_history() -> None:
    """On the alternate screen the seed must not include stale primary history.

    ``capture-pane -S -`` on an alt-screen pane returns the primary buffer's
    scrollback from before the app switched — lines that were never part of
    the app's UI. The bridge must capture the visible screen only there.
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    # 50 primary-screen "OLD" lines, then enter the alternate screen and draw.
    sock, target = await _new_private_tmux(
        "python3 -c 'import sys,time\n"
        'for i in range(50): sys.stdout.write(f"OLD-{i}\\r\\n")\n'
        'sys.stdout.write("\\x1b[?1049h")\n'
        'for r in range(1,25): sys.stdout.write(f"\\x1b[{r};1HALT-row{r}")\n'
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.5)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        assert seed.count(b"OLD-") == 0, (
            f"alt-screen seed leaked {seed.count(b'OLD-')} stale primary-history lines"
        )
        assert b"ALT-row" in seed, "alt-screen visible content missing from seed"
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_replays_alt_screen_and_mouse_modes() -> None:
    """The seed replays the pane program's screen/input modes.

    capture-pane records cells only; a TUI that entered the alternate screen
    and enabled mouse tracking BEFORE this client attached (OpenCode, vim)
    would otherwise leave the browser xterm believing no tracking is active —
    wheel events then send nothing and the view cannot scroll.
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    # The OpenCode/bubbletea shape: alt screen + any-motion mouse + SGR.
    sock, target = await _new_private_tmux(
        "python3 -c 'import sys,time; "
        'sys.stdout.write("\\x1b[?1049h\\x1b[?1003h\\x1b[?1006h\\x1b[1;1HTUI"); '
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.5)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        # Alt screen entered BEFORE the clear+content so the seed paints into
        # the alt buffer, never into primary-screen scrollback.
        assert seed.startswith(b"\x1b[?1049h"), f"seed prelude missing 1049h: {seed[:16]!r}"
        assert b"\x1b[?1003h" in seed, "mouse any-motion mode not replayed"
        assert b"\x1b[?1006h" in seed, "SGR mouse encoding not replayed"
        # Modes the program never set stay unset.
        assert b"\x1b[?1002h" not in seed
        assert b"\x1b[?1000h" not in seed
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_rejoins_soft_wrapped_lines() -> None:
    """A pane line wrapped across rows seeds as one logical line.

    ``capture-pane`` without ``-J`` emits one entry per screen row, so a long
    line would seed into xterm as hard lines and copying it back out would
    insert a newline at each wrap point (xterm only rejoins rows it flagged
    as wrapped itself).
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    # 150 chars in an 80-col pane wraps across two rows.
    sock, target = await _new_private_tmux(
        'python3 -c \'import sys,time; sys.stdout.write("x" * 150); '
        "sys.stdout.flush(); time.sleep(30)'"
    )
    await asyncio.sleep(0.5)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        assert b"x" * 150 in seed, "soft-wrapped line was not rejoined in the seed"
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(
    not _HAS_TMUX_BRACKET_PASTE_FLAG,
    reason="tmux #{bracket_paste_flag} requires tmux >= 3.7",
)
@pytest.mark.asyncio
async def test_seed_replays_bracketed_paste_mode() -> None:
    """The seed replays bracketed paste when the pane program enabled it.

    A shell/TUI that enabled bracketed paste (``?2004h``) BEFORE this client
    attached would otherwise leave the browser xterm unaware, so a multi-line
    paste arrives as raw newlines and readline executes each line on arrival.
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    sock, target = await _new_private_tmux(
        "python3 -c 'import sys,time; "
        'sys.stdout.write("\\x1b[?2004h"); sys.stdout.flush(); time.sleep(30)\''
    )
    await asyncio.sleep(0.5)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        assert b"\x1b[?2004h" in seed, "bracketed paste mode not replayed in seed"
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_seed_plain_shell_replays_no_modes() -> None:
    """A primary-screen pane with no mouse tracking gets no mode escapes.

    Spurious enables would put the browser xterm on the alt buffer (killing
    native scrollback) or swallow wheel events into mouse reports the shell
    can't use.
    """
    from omnigent.terminals.control_bridge import _run_tmux_capture

    sock, target = await _new_private_tmux("bash")
    await asyncio.sleep(0.5)
    try:
        seed = await _run_tmux_capture(str(sock), target)
        assert seed is not None
        for mode in (b"?1049h", b"?1000h", b"?1002h", b"?1003h", b"?1005h", b"?1006h", b"?1h"):
            assert b"\x1b[" + mode not in seed, f"spurious mode enable {mode!r} in seed"
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_tmux_clipboard_buffer_read_is_exact_and_bounded(tmp_path: Path) -> None:
    """Named buffer reads preserve bytes and reject missing/oversized buffers."""
    sock, _target = await _new_private_tmux("sleep 30")
    tmux = shutil.which("tmux")
    assert tmux
    try:
        payload = b"exact\x00bytes\n"
        payload_path = tmp_path / "clipboard.bin"
        payload_path.write_bytes(payload)
        proc = await asyncio.create_subprocess_exec(
            tmux,
            "-S",
            str(sock),
            "load-buffer",
            "-b",
            "buffer-exact",
            str(payload_path),
        )
        await proc.communicate()
        assert proc.returncode == 0
        assert await _read_tmux_buffer(tmux, str(sock), "buffer-exact") == payload
        assert await _read_tmux_buffer(tmux, str(sock), "buffer-missing") is None

        payload_path.write_bytes(b"X" * (1024 * 1024 + 1))
        proc = await asyncio.create_subprocess_exec(
            tmux,
            "-S",
            str(sock),
            "load-buffer",
            "-b",
            "buffer-oversized",
            str(payload_path),
        )
        await proc.communicate()
        assert proc.returncode == 0
        assert await _read_tmux_buffer(tmux, str(sock), "buffer-oversized") is None
    finally:
        await _kill_tmux(sock)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_forwards_recent_copy_buffer_as_text_frame() -> None:
    """A copy after input on this attach becomes a bounded clipboard message."""
    sock, target = await _new_private_tmux("sleep 30")
    await asyncio.sleep(0.2)

    ws = _FakeWebSocket(inbound=[{"type": "websocket.receive", "bytes": b"x"}])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    await asyncio.sleep(0.5)

    tmux = shutil.which("tmux")
    assert tmux
    # TUI applications may update tmux's paste buffer directly rather than
    # entering tmux's outer copy-mode UI, especially over control transport.
    copied = "copied λ\nsecond line".encode()
    proc = await asyncio.create_subprocess_exec(
        tmux,
        "-S",
        str(sock),
        "set-buffer",
        "-b",
        "buffer-copy-test",
        copied.decode(),
    )
    await proc.communicate()
    assert proc.returncode == 0

    async def _clipboard_arrived() -> bool:
        for _ in range(50):
            if ws.clipboard_messages:
                return True
            await asyncio.sleep(0.05)
        return False

    assert await _clipboard_arrived(), "clipboard control frame was not sent"
    message = json.loads(ws.clipboard_messages[-1])
    assert message["type"] == "clipboard-write"
    assert message["encoding"] == "base64"
    assert base64.b64decode(message["data"]) == copied

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_ignores_copy_without_recent_input() -> None:
    """A buffer update not attributable to this attach must not copy locally."""
    sock, target = await _new_private_tmux("sleep 30")
    await asyncio.sleep(0.2)

    ws = _FakeWebSocket(inbound=[])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    await asyncio.sleep(0.5)

    tmux = shutil.which("tmux")
    assert tmux
    proc = await asyncio.create_subprocess_exec(
        tmux, "-S", str(sock), "set-buffer", "-b", "buffer-unrelated", "secret"
    )
    await proc.communicate()
    await asyncio.sleep(0.3)
    assert ws.clipboard_messages == []

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.parametrize(
    ("read_only", "recent_input", "sandbox"),
    [
        (False, True, "none"),
        (False, False, "none"),
        (True, True, "none"),
        pytest.param(
            False,
            True,
            "darwin_seatbelt",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox"),
        ),
    ],
)
async def test_native_pbcopy_uses_consent_transport_not_host_clipboard(
    tmp_path: Path, read_only: bool, recent_input: bool, sandbox: str
) -> None:
    """A real pane's pbcopy reaches only the eligible browser attachment."""
    native_bin = tmp_path / "host-bin"
    native_bin.mkdir()
    bypass_marker = tmp_path / "host-clipboard-written"
    native_copy = native_bin / "pbcopy"
    native_copy.write_text(f"#!/bin/sh\ncat > {shlex.quote(str(bypass_marker))}\n")
    native_copy.chmod(0o700)
    read_paths = [str(Path(__file__).resolve().parents[2])]
    if sandbox != "none":
        # An isolated worktree may share an editable venv with another checkout.
        source_query = (
            "from pathlib import Path; import omnigent; "
            "print(Path(omnigent.__file__).resolve().parent.parent)"
        )
        installed_source = subprocess.check_output(
            [sys.executable, "-I", "-c", source_query],
            text=True,
            timeout=5,
        ).strip()
        read_paths.append(installed_source)
    created = create_terminal_instance(
        name="copy-test",
        session_key="main",
        spec=TerminalEnvSpec(
            command="bash",
            args=["--noprofile", "--norc"],
            env={"PATH": f"{native_bin}{os.pathsep}{os.environ['PATH']}"},
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=str(tmp_path),
                sandbox=OSEnvSandboxSpec(type=sandbox, read_paths=read_paths),
            ),
        ),
    )
    instance = created.instance
    ws = _FakeWebSocket(
        inbound=[{"type": "websocket.receive", "bytes": b"\r"}] if recent_input else []
    )
    task: asyncio.Task[None] | None = None
    try:
        await instance.launch(cwd=created.cwd)
        task = asyncio.create_task(
            bridge_tmux_control_to_websocket(
                ws,
                socket_path=str(instance.socket_path),
                tmux_target=instance.tmux_target,
                read_only=read_only,
            )
        )
        for _ in range(100):
            if ws.sent:
                break
            await asyncio.sleep(0.02)
        assert ws.sent, "terminal did not attach"
        await asyncio.sleep(0.1)
        copied = "native copy λ\nsecond line\n"
        done = instance.private_dir / "copy-done"
        await instance.send(
            text=f"printf %s {shlex.quote(copied)} | pbcopy && touch {shlex.quote(str(done))}"
        )
        for _ in range(100):
            if done.exists():
                break
            await asyncio.sleep(0.03)
        assert done.exists(), b"".join(ws.sent).decode(errors="replace")
        assert not bypass_marker.exists(), "native pbcopy bypassed browser consent"
        if recent_input and not read_only:
            for _ in range(100):
                if ws.clipboard_messages:
                    break
                await asyncio.sleep(0.02)
            assert ws.clipboard_messages, "native copy never reached the browser consent transport"
            message = json.loads(ws.clipboard_messages[-1])
            assert message["type"] == "clipboard-write"
            assert base64.b64decode(message["data"]).decode() == copied
        else:
            await asyncio.sleep(0.2)
            assert not ws.clipboard_messages
        if sandbox != "none":
            probe = instance.private_dir / "control-socket-probe"
            await instance.send(
                text=(
                    f"if tmux -S {shlex.quote(str(instance.socket_path))} show-options -g "
                    f">/dev/null 2>&1; then printf exposed; else printf denied; fi "
                    f"> {shlex.quote(str(probe))}"
                )
            )
            for _ in range(100):
                if probe.exists() and probe.read_text():
                    break
                await asyncio.sleep(0.02)
            assert probe.read_text() == "denied"
    finally:
        if task is not None:
            await _kill_and_join(instance.socket_path, task)
        await instance.close()


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_read_only_drops_input() -> None:
    """read_only=True must not inject typed bytes into the pane."""
    sock, target = await _new_private_tmux("cat")
    await asyncio.sleep(0.2)

    ws = _FakeWebSocket(inbound=[{"type": "websocket.receive", "bytes": b"should-not-appear\r"}])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=True
        )
    )
    await asyncio.sleep(0.8)
    assert b"should-not-appear" not in b"".join(ws.sent)

    tmux = shutil.which("tmux")
    assert tmux
    proc = await asyncio.create_subprocess_exec(
        tmux, "-S", str(sock), "set-buffer", "-b", "buffer-read-only", "secret"
    )
    await proc.communicate()
    await asyncio.sleep(0.2)
    assert ws.clipboard_messages == []

    await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_bridge_read_only_viewer_does_not_block_harness_send_keys() -> None:
    """A read-only viewer must not stop the harness from typing into the pane.

    tmux >= 3.7 rejects ``send-keys`` with "client is read-only" when the
    implicit target client (the most recently active one) was attached with
    ``-r``. Harnesses run plain ``send-keys -t <pane>``, so a viewer attached
    with ``-r`` broke chat delivery for the owner.
    """
    tmux = shutil.which("tmux")
    assert tmux
    sock, target = await _new_private_tmux("cat")
    ws = _FakeWebSocket(inbound=[])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=True
        )
    )
    try:
        flags = ""
        for _ in range(50):
            proc = await asyncio.create_subprocess_exec(
                tmux,
                "-S",
                str(sock),
                "list-clients",
                "-F",
                "#{client_flags}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            flags = out.decode().strip()
            if flags:
                break
            await asyncio.sleep(0.1)
        client_flags = flags.split(",")
        # Checked directly because tmux < 3.7 accepts the send-keys below
        # even from behind a ``-r`` viewer.
        assert "read-only" not in client_flags, flags
        assert "ignore-size" in client_flags, flags

        proc = await asyncio.create_subprocess_exec(
            tmux,
            "-S",
            str(sock),
            "send-keys",
            "-t",
            target,
            "-l",
            "typed-by-harness",
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        assert proc.returncode == 0, err.decode()
        for _ in range(50):
            if b"typed-by-harness" in b"".join(ws.sent):
                break
            await asyncio.sleep(0.1)
        assert b"typed-by-harness" in b"".join(ws.sent)
    finally:
        await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_control_attach_pins_client_term_over_inherited_dumb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control client reports a real TERM even when the runner env is ``dumb``.

    A pane TUI (e.g. Codex) reads the attached client's ``#{client_termname}``
    over its own $TERM and refuses to start when it sees ``dumb``. A runner
    launched non-interactively can inherit ``TERM=dumb``, so the bridge must pin
    a real terminal type on the attach regardless of the inherited value.
    """
    tmux = shutil.which("tmux")
    assert tmux
    # Simulate a runner whose environment carries a non-interactive ``dumb``.
    monkeypatch.setenv("TERM", "dumb")

    sock, target = await _new_private_tmux("sleep 30")
    ws = _FakeWebSocket(inbound=[])
    task = asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=False
        )
    )
    try:
        termname = ""
        for _ in range(50):
            proc = await asyncio.create_subprocess_exec(
                tmux,
                "-S",
                str(sock),
                "list-clients",
                "-F",
                "#{client_termname}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            termname = out.decode().strip()
            if termname:
                break
            await asyncio.sleep(0.1)
        assert termname == "xterm-256color", (
            f"attached control client reported TERM {termname!r}; a leaked "
            "'dumb' makes a pane TUI (Codex) refuse to start"
        )
    finally:
        await _kill_and_join(sock, task)


async def _tmux_output(sock: Path, *args: str) -> str:
    tmux = shutil.which("tmux")
    assert tmux
    proc = await asyncio.create_subprocess_exec(
        tmux,
        "-S",
        str(sock),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return out.decode().strip()


def _resize_frame(cols: int, rows: int) -> dict[str, object]:
    resize = {"type": "resize", "cols": cols, "rows": rows}
    return {"type": "websocket.receive", "text": json.dumps(resize)}


class _LiveWebSocket(_FakeWebSocket):
    """Fake browser whose frames the test sends while the bridge runs."""

    def __init__(self, *frames: dict[str, object]) -> None:
        super().__init__(inbound=[])
        self.frames: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        for frame in frames:
            self.frames.put_nowait(frame)

    async def receive(self) -> dict[str, object]:
        return await self.frames.get()


def _input_frame(data: bytes) -> dict[str, object]:
    return {"type": "websocket.receive", "bytes": data}


def _start_bridge(
    ws: _FakeWebSocket, sock: Path, target: str, *, read_only: bool = False
) -> asyncio.Task[None]:
    return asyncio.create_task(
        bridge_tmux_control_to_websocket(
            ws, socket_path=str(sock), tmux_target=target, read_only=read_only
        )
    )


async def _window_width(sock: Path, target: str) -> int:
    return int(await _tmux_output(sock, "display-message", "-p", "-t", target, "#{window_width}"))


async def _client_widths(sock: Path) -> list[int]:
    widths = await _tmux_output(sock, "list-clients", "-F", "#{client_width}")
    return sorted(map(int, widths.split()))


async def _settled_window_width(sock: Path, target: str) -> int:
    """Read the window width once, after the bridges have had time to act.

    Any tmux command recomputes window sizes when it exits, so polling would
    hide a size the bridge left stale.
    """
    await asyncio.sleep(0.5)
    return await _window_width(sock, target)


async def _wait_for(query: Callable[[], Awaitable[object]], expected: object) -> None:
    """Wait until *query* returns *expected*, reporting its last result."""
    observed = None
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(10):
            while (observed := await query()) != expected:
                await asyncio.sleep(0.05)
    assert observed == expected, f"observed {observed!r}, expected {expected!r}"


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_waiting_owner_takes_window_size_when_it_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A narrow owner that only opens the pane keeps the window's size until it types.

    Focus reports and xterm.js's answers to the pane's queries are not typing.
    The window returns to the desktop's size once the phone leaves.
    """
    now = 1000.0
    monkeypatch.setattr("omnigent.terminals.control_bridge._monotonic", lambda: now)
    sock, target = await _new_private_tmux("read go; printf '\\033[6n'; cat")
    desktop = _LiveWebSocket(_resize_frame(160, 40))
    phone = _LiveWebSocket(_resize_frame(45, 40))
    tasks = [_start_bridge(desktop, sock, target)]

    async def _phone_received_cursor_request() -> bool:
        return b"\x1b[6n" in b"".join(phone.sent)

    try:
        await _wait_for(lambda: _window_width(sock, target), 160)
        tasks.append(_start_bridge(phone, sock, target))
        await _wait_for(lambda: _client_widths(sock), [45, 160])
        assert await _settled_window_width(sock, target) == 160, (
            "a 45-column phone that only opened the pane shrank the shared window"
        )

        for report in (b"\x1b[I", b"\x1b[O", b"\x1b[?2026;2$y", b"\x1b]11;rgb:0/0/0\x1b\\"):
            phone.frames.put_nowait(_input_frame(report))
        phone.frames.put_nowait(_resize_frame(50, 40))
        assert await _settled_window_width(sock, target) == 160

        await _tmux_output(sock, "send-keys", "-t", target, "go", "Enter")
        await _wait_for(_phone_received_cursor_request, True)
        shift_f3 = b"\x1b[1;2R"
        phone.frames.put_nowait(_input_frame(shift_f3))
        assert await _settled_window_width(sock, target) == 160, (
            "the phone's answer to the pane's cursor position request counted as typing"
        )

        now += _CURSOR_REPLY_WINDOW_S + 1
        phone.frames.put_nowait(_input_frame(shift_f3))
        assert await _settled_window_width(sock, target) == 50

        phone.frames.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(tasks[1], timeout=10)
        assert await _settled_window_width(sock, target) == 160
    finally:
        for task in tasks:
            await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_waiting_owner_takes_window_size_when_sizing_owner_leaves() -> None:
    """Once the sizing owner detaches, a waiting owner sizes the window, not a viewer."""
    sock, target = await _new_private_tmux("cat")
    desktop = _LiveWebSocket(_resize_frame(160, 40))
    phone = _LiveWebSocket(_resize_frame(45, 40))
    viewer = _LiveWebSocket(_resize_frame(30, 40))
    tasks = [_start_bridge(desktop, sock, target)]
    try:
        await _wait_for(lambda: _window_width(sock, target), 160)
        tasks.append(_start_bridge(phone, sock, target))
        await _wait_for(lambda: _client_widths(sock), [45, 160])
        # Attached last, the viewer would win tmux's fallback once every client
        # is ignore-size.
        tasks.append(_start_bridge(viewer, sock, target, read_only=True))
        await _wait_for(lambda: _client_widths(sock), [30, 45, 160])
        assert await _window_width(sock, target) == 160

        desktop.frames.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(tasks[0], timeout=10)
        assert await _settled_window_width(sock, target) == 45
    finally:
        for task in tasks:
            await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_waiting_owner_takes_window_size_when_sizing_owner_leaves_during_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sizing owner that detaches before a waiting owner's attach completes hands over."""
    sock, target = await _new_private_tmux("cat")
    desktop = _LiveWebSocket(_resize_frame(160, 40))
    phone = _LiveWebSocket(_resize_frame(45, 40))
    viewer = _LiveWebSocket(_resize_frame(30, 40))
    tasks = [_start_bridge(desktop, sock, target)]
    queried: list[bool] = []

    async def _desktop_leaves_after_query(*args: str) -> bool:
        monkeypatch.undo()
        queried.append(await _client_sizes_window(*args))
        desktop.frames.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(tasks[0], timeout=10)
        return queried[-1]

    try:
        await _wait_for(lambda: _window_width(sock, target), 160)
        monkeypatch.setattr(
            "omnigent.terminals.control_bridge._client_sizes_window", _desktop_leaves_after_query
        )
        tasks.append(_start_bridge(phone, sock, target))
        await _wait_for(lambda: _client_widths(sock), [45])
        assert queried == [True]
        tasks.append(_start_bridge(viewer, sock, target, read_only=True))
        await _wait_for(lambda: _client_widths(sock), [30, 45])
        assert await _settled_window_width(sock, target) == 45
    finally:
        for task in tasks:
            await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
async def test_output_during_client_query_reaches_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pane output written while an owner's client query runs reaches its browser."""
    sock, target = await _new_private_tmux("cat")
    browser = _LiveWebSocket(_resize_frame(80, 24))

    async def _pane_prints_during_query(*args: str) -> bool:
        await _tmux_output(sock, "send-keys", "-t", target, "-l", "printed-during-query")
        await asyncio.sleep(0.3)
        return await _client_sizes_window(*args)

    async def _browser_received_output() -> bool:
        return b"printed-during-query" in b"".join(browser.sent)

    monkeypatch.setattr(
        "omnigent.terminals.control_bridge._client_sizes_window", _pane_prints_during_query
    )
    task = _start_bridge(browser, sock, target)
    try:
        await _wait_for(_browser_received_output, True)
    finally:
        await _kill_and_join(sock, task)


@pytest.mark.skipif(not _HAS_TMUX, reason="tmux not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("handover", ["browser types", "local terminal switches session"])
async def test_browser_owner_keeps_local_terminal_size_until_handover(handover: str) -> None:
    """A browser opening a session also attached from a local terminal keeps that size.

    It takes the window size once it types or the local terminal leaves the session.
    """
    tmux = shutil.which("tmux")
    assert tmux
    sock, target = await _new_private_tmux("cat")
    pty_fds: list[int] = []
    local_terminal: subprocess.Popen[bytes] | None = None
    browser = _LiveWebSocket(_resize_frame(160, 40))
    tasks: list[asyncio.Task[None]] = []
    try:
        pty_fds.extend(pty.openpty())
        tty = pty_fds[1]
        fcntl.ioctl(tty, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 70, 0, 0))
        local_terminal = subprocess.Popen(
            [tmux, "-S", str(sock), "attach", "-t", target],
            stdin=tty,
            stdout=tty,
            stderr=tty,
            start_new_session=True,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        await _wait_for(lambda: _window_width(sock, target), 70)
        tasks.append(_start_bridge(browser, sock, target))
        await _wait_for(lambda: _client_widths(sock), [70, 160])
        assert await _settled_window_width(sock, target) == 70

        if handover == "browser types":
            browser.frames.put_nowait(_input_frame(b"x"))
        else:
            await _tmux_output(sock, "new-session", "-d", "-s", "other", "cat")
            await _tmux_output(sock, "switch-client", "-c", os.ttyname(tty), "-t", "other")
        await _wait_for(lambda: _window_width(sock, target), 160)
    finally:
        for task in tasks:
            await _kill_and_join(sock, task)
        await _kill_tmux(sock)
        if local_terminal is not None:
            local_terminal.kill()
            local_terminal.wait()
        for fd in pty_fds:
            os.close(fd)


class _FakeClientQuery:
    """``list-clients`` stand-in that exits with *returncode*, or hangs if ``None``."""

    def __init__(self, returncode: int | None) -> None:
        self.returncode = returncode
        self.killed = False
        self.waited = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.returncode is None:
            await asyncio.Event().wait()
        return b"attached,focused\n", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int | None:
        self.waited = True
        return self.returncode


@pytest.mark.parametrize("failure", ["spawn", "exit", "timeout"])
@pytest.mark.asyncio
async def test_client_sizes_window_fails_open(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A failed client query must leave the owner attaching as an ordinary sizing client."""
    proc = _FakeClientQuery(returncode=None if failure == "timeout" else 1)

    async def _spawn(*_args: object, **_kwargs: object) -> _FakeClientQuery:
        if failure == "spawn":
            raise FileNotFoundError("tmux")
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr("omnigent.terminals.control_bridge._CLIENT_QUERY_TIMEOUT_S", 0.01)
    assert not await _client_sizes_window("tmux", "socket", "main")
    reaped = failure == "timeout"
    assert (proc.killed, proc.waited) == (reaped, reaped)


@pytest.mark.asyncio
async def test_client_sizes_window_cancellation_reaps_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the client query kills and awaits its tmux child."""
    proc = _FakeClientQuery(returncode=None)

    async def _spawn(*_args: object, **_kwargs: object) -> _FakeClientQuery:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    task = asyncio.create_task(_client_sizes_window("tmux", "socket", "main"))
    await asyncio.sleep(0)
    assert task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (proc.killed, proc.waited) == (True, True)
