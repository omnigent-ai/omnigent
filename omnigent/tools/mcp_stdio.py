"""Stdio MCP client transport that reads a long reply line in linear time.

The ``mcp`` 1.x SDK's :func:`mcp.client.stdio.stdio_client` frames the
server's stdout with ``lines = (buffer + chunk).split("\\n")`` on every pipe
read. A JSON-RPC message is one line, so while a large reply arrives each
read copies and rescans everything received so far: an N-byte reply costs
O(N²) work on the event loop. A 20 MB tool result takes about 3 s of CPU to
frame, and the loop serves nothing else meanwhile. Upstream fixed the reader
on its 2.x line (modelcontextprotocol/python-sdk#4008); 1.x still has it.

:func:`stdio_client` here is the 1.x SDK's ``stdio_client`` with that fix:
it keeps the reads of a partial line in a list and joins them once, when a
newline arrives. Everything else is the SDK's: the same
:class:`~mcp.client.stdio.StdioServerParameters`, environment, process
start (its own session / Windows job object), stderr, encoding and error
handler, message parsing, stdin writes and the stdio shutdown sequence
(close stdin, wait, then terminate the process tree).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TextIO

import anyio
import anyio.lowlevel
import mcp.types as types
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from anyio.streams.text import TextReceiveStream
from mcp.client.stdio import (
    PROCESS_TERMINATION_TIMEOUT,
    StdioServerParameters,
    _create_platform_compatible_process,
    _get_executable_command,
    _terminate_process_tree,
    get_default_environment,
)
from mcp.shared.message import SessionMessage

logger = logging.getLogger(__name__)


@asynccontextmanager
async def stdio_client(
    server: StdioServerParameters, errlog: TextIO = sys.stderr
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    """
    Spawn a stdio MCP server and talk JSON-RPC to it over stdin/stdout.

    A drop-in for :func:`mcp.client.stdio.stdio_client` whose stdout reader
    takes time linear in the size of each message.

    :param server: How to start the server process.
    :param errlog: Where the server's stderr goes.
    :yields: ``(read_stream, write_stream)``: parsed messages (or the
        exception a line failed to parse with) from the server, and
        messages to send to it.
    :raises OSError: If the process can't be started.
    """
    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
    read_stream_writer: MemoryObjectSendStream[SessionMessage | Exception]
    write_stream: MemoryObjectSendStream[SessionMessage]
    write_stream_reader: MemoryObjectReceiveStream[SessionMessage]

    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

    try:
        process = await _create_platform_compatible_process(
            command=_get_executable_command(server.command),
            args=server.args,
            env=(
                {**get_default_environment(), **server.env}
                if server.env is not None
                else get_default_environment()
            ),
            errlog=errlog,
            cwd=server.cwd,
        )
    except OSError:
        await read_stream.aclose()
        await write_stream.aclose()
        await read_stream_writer.aclose()
        await write_stream_reader.aclose()
        raise

    async def stdout_reader() -> None:
        assert process.stdout, "Opened process is missing stdout"
        try:
            async with read_stream_writer:
                # The reads of the line in progress. Joined only once a newline
                # arrives, so a line costs time linear in its length however
                # many reads it spans.
                pending: list[str] = []
                async for chunk in TextReceiveStream(
                    process.stdout,
                    encoding=server.encoding,
                    errors=server.encoding_error_handler,
                ):
                    pending.append(chunk)
                    if "\n" not in chunk:
                        continue
                    *lines, rest = "".join(pending).split("\n")
                    pending = [rest]
                    for line in lines:
                        try:
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            logger.exception("Failed to parse JSONRPC message from server")
                            await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(SessionMessage(message))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdin_writer() -> None:
        assert process.stdin, "Opened process is missing stdin"
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    json = session_message.message.model_dump_json(
                        by_alias=True, exclude_none=True
                    )
                    await process.stdin.send(
                        (json + "\n").encode(
                            encoding=server.encoding,
                            errors=server.encoding_error_handler,
                        )
                    )
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as tg, process:
        tg.start_soon(stdout_reader)
        tg.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            # MCP stdio shutdown: close the server's stdin, give it time to
            # exit, then terminate its process tree (SIGTERM, then SIGKILL).
            if process.stdin:
                # stdin might already be closed.
                with suppress(Exception):
                    await process.stdin.aclose()
            try:
                with anyio.fail_after(PROCESS_TERMINATION_TIMEOUT):
                    await process.wait()
            except TimeoutError:
                await _terminate_process_tree(process)
            except ProcessLookupError:
                pass
            await read_stream.aclose()
            await write_stream.aclose()
            await read_stream_writer.aclose()
            await write_stream_reader.aclose()
