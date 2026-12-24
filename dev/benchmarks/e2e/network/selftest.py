"""Self-test for fault_proxy against a local echo server (no Omnigent needed).

uv run --no-sync python -m dev.benchmarks.e2e.network.selftest
"""

from __future__ import annotations

import asyncio
import time

from .fault_proxy import FaultProxy


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass
    writer.close()


async def _rtt(port: int, payload: bytes = b"GET / x\r\n") -> tuple[float, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    start = time.monotonic()
    writer.write(payload)
    await writer.drain()
    got = b""
    while len(got) < len(payload):
        got += await reader.read(65536)
    return (time.monotonic() - start) * 1000, writer


async def main() -> None:
    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    proxy = FaultProxy("t", "127.0.0.1", server.sockets[0].getsockname()[1])
    port = await proxy.start()
    for rtt in (0, 50, 200):
        proxy.config.set_rtt(rtt)
        ms, w = await _rtt(port)
        print(f"rtt={rtt}: first exchange incl. connect {ms:.0f} ms (expect ~{2 * rtt})")
        w.close()
    proxy.config.set_rtt(0)
    proxy.config.bandwidth_bps = 1_000_000
    ms, w = await _rtt(port, b"x" * 125_000)
    print(f"1 Mbit, 125 kB echo: {ms:.0f} ms (expect 1000-2000: 1 s each way, echo pipelines)")
    w.close()
    proxy.config.bandwidth_bps = 0
    await proxy.blackhole(0.5, classes=["other"])
    ms, w = await _rtt(port)
    print(f"0.5 s black-hole: {ms:.0f} ms (expect >=500)")
    reader = await asyncio.open_connection("127.0.0.1", port)
    reader[1].write(b"GET / x\r\n")
    await asyncio.sleep(0.1)
    print("reset", await proxy.reset_all())
    try:
        data = await reader[0].read(10)
        data = await reader[0].read(10)
        print("after RST read:", data)
    except ConnectionResetError:
        print("after RST: ConnectionResetError (expected)")


if __name__ == "__main__":
    asyncio.run(main())
