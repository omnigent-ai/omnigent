"""Framing of :func:`omnigent.tools.mcp_stdio.stdio_client` against a real subprocess.

The server writes its stdout in fragments with pauses between them, so the
client sees separate pipe reads: a message split mid-line, a read that ends one
message and packs the next, a CRLF-framed message, a line that isn't JSON-RPC
and a message spanning many reads. Every message must arrive whole and in order.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import anyio
import pytest
from mcp import StdioServerParameters
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCRequest

from omnigent.tools.mcp_stdio import stdio_client

pytestmark = pytest.mark.posix_only


def _ping(rpc_id: int) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": "ping"}).encode()


_LONG_TEXT = " ".join(str(n) for n in range(200_000))  # about 1.3 MB: many 64 KiB reads


@pytest.mark.anyio
async def test_messages_split_packed_and_long_are_reframed_whole(tmp_path: Path) -> None:
    long_note = json.dumps(
        {"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": _LONG_TEXT}}
    ).encode()
    fragments = [
        _ping(1)[:7],
        _ping(1)[7:] + b"\n" + _ping(2) + b"\n" + _ping(3)[:5],
        _ping(3)[5:] + b"\r\n",
        b"not json\n",
        long_note[: len(long_note) // 2],
        long_note[len(long_note) // 2 :] + b"\n" + _ping(4),
        b"\n",
    ]
    server = tmp_path / "fragments.py"
    server.write_text(
        textwrap.dedent(
            f"""
            import sys, time
            for fragment in {fragments!r}:
                sys.stdout.buffer.write(fragment)
                sys.stdout.buffer.flush()
                time.sleep(0.05)
            sys.stdin.read()
            """
        )
    )
    received: list[SessionMessage | Exception] = []
    with anyio.fail_after(30):
        async with stdio_client(
            StdioServerParameters(command=sys.executable, args=[str(server)])
        ) as (read_stream, _write_stream):
            while len(received) < 6:
                received.append(await read_stream.receive())

    def request(item: SessionMessage | Exception) -> JSONRPCRequest | None:
        if isinstance(item, SessionMessage) and isinstance(item.message.root, JSONRPCRequest):
            return item.message.root
        return None

    assert [r.id for r in map(request, received[:3]) if r] == [1, 2, 3]
    assert isinstance(received[3], Exception)
    note = received[4]
    assert isinstance(note, SessionMessage)
    assert note.message.root.model_dump()["params"]["data"] == _LONG_TEXT
    last = request(received[5])
    assert last is not None and last.id == 4


@pytest.mark.anyio
async def test_messages_written_to_the_server_arrive_one_per_line(tmp_path: Path) -> None:
    server = tmp_path / "echo.py"
    server.write_text(
        "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n"
    )
    with anyio.fail_after(30):
        async with stdio_client(
            StdioServerParameters(command=sys.executable, args=[str(server)])
        ) as (read_stream, write_stream):
            for rpc_id in (1, 2):
                await write_stream.send(
                    SessionMessage(JSONRPCMessage.model_validate_json(_ping(rpc_id)))
                )
            echoed = [await read_stream.receive() for _ in range(2)]
    assert [item.message.root.id for item in echoed if isinstance(item, SessionMessage)] == [1, 2]
