"""Runner discovery must not inspect connections belonging to other owners."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from omnigent.runner.transports.ws_tunnel import registry
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from tests._helpers.live_server import isolated_local_server

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROBE_PREFIX = "RUNNER_LIST_PROBE "
_SERVER_BOOTSTRAP = """
import json
import sys
from pathlib import Path

from omnigent.runner.transports.ws_tunnel import registry

assert Path(registry.__file__).resolve().is_relative_to(Path.cwd())
lookups = 0
candidates = 0
changed_owner = None

def observe(frame, event, value):
    global lookups, candidates, changed_owner
    if frame.f_code.co_name == "list_runners":
        if event == "call":
            lookups = candidates = 0
        elif event == "return":
            if changed_owner is not None:
                session, owner = changed_owner
                session.owner = owner
                changed_owner = None
            if not isinstance(value, dict):
                return
            tag = frame.f_locals["request"].headers.get("X-Runner-List-Probe")
            if tag:
                print("RUNNER_LIST_PROBE " + json.dumps({
                    "tag": tag,
                    "lookups": lookups,
                    "candidates": candidates,
                }), flush=True)
    elif frame.f_back is not None and frame.f_back.f_code.co_name == "list_runners":
        if event == "call" and frame.f_code is registry.TunnelRegistry.get.__code__:
            lookups += 1
        elif (
            event == "return"
            and frame.f_code is registry.TunnelRegistry.online_runner_ids.__code__
        ):
            candidates = len(value)
            request = frame.f_back.f_locals["request"]
            if request.headers.get("X-Runner-List-Probe") == "ownership_recheck":
                session = frame.f_locals["self"].get("runner_alice")
                changed_owner = session, session.owner
                session.owner = "other@example.test"

sys.setprofile(observe)
from omnigent.cli import main

main()
"""


async def _answer_pings(socket: ClientConnection) -> None:
    try:
        async for raw in socket:
            assert isinstance(raw, str)
            frame = decode_frame(raw)
            if isinstance(frame, PingFrame):
                await socket.send(encode_frame(PongFrame(ts=frame.ts)))
    except ConnectionClosed:
        pass


async def _exercise_runner_listing(base_url: str) -> None:
    alice = "alice@example.test"
    bob = "bob@example.test"
    readers: list[asyncio.Task[None]] = []
    try:
        async with AsyncExitStack() as resources:
            client = await resources.enter_async_context(
                httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=30)
            )

            async def listing(owner: str, *, tag: str = "") -> list[dict[str, Any]]:
                response = await client.get(
                    "/v1/runners",
                    headers={"X-Forwarded-Email": owner, "X-Runner-List-Probe": tag},
                )
                assert response.status_code == 200, response.text
                return response.json()["data"]

            async def wait_for_runners(owner: str, expected: set[str]) -> list[str]:
                async with asyncio.timeout(30):
                    while True:
                        found = [row["runner_id"] for row in await listing(owner)]
                        if set(found) == expected:
                            return found
                        await asyncio.sleep(0.02)

            async def connect_runner(runner_id: str, owner: str) -> ClientConnection:
                socket = await resources.enter_async_context(
                    connect(
                        base_url.replace("http://", "ws://") + f"/v1/runners/{runner_id}/tunnel",
                        additional_headers={"X-Forwarded-Email": owner},
                        open_timeout=30,
                        close_timeout=5,
                    )
                )
                await socket.send(
                    encode_frame(
                        HelloFrame(
                            runner_version="0.1.0",
                            frame_protocol_version=1,
                            harnesses=["fixture"],
                        )
                    )
                )
                readers.append(asyncio.create_task(_answer_pings(socket)))
                return socket

            alice_id = "runner_alice"
            alice_socket = await connect_runner(alice_id, alice)
            await wait_for_runners(alice, {alice_id})
            foreign: dict[str, ClientConnection] = {}
            for total in (0, 8, 32, 64):
                for index in range(len(foreign), total):
                    runner_id = f"runner_bob_{index}"
                    foreign[runner_id] = await connect_runner(runner_id, bob)
                bob_order = await wait_for_runners(bob, set(foreign))
                assert await listing(alice, tag=f"connections_{total + 1}") == [
                    {"runner_id": alice_id, "online": True, "harnesses": ["fixture"]}
                ]

            # The route must recheck ownership after its indexed snapshot.
            assert await listing(alice, tag="ownership_recheck") == []
            assert [row["runner_id"] for row in await listing(alice)] == [alice_id]

            # Newest-wins changes ownership as well as insertion order.
            old_socket = foreign["runner_bob_0"]
            replacement = await connect_runner("runner_bob_0", alice)
            await asyncio.wait_for(old_socket.wait_closed(), timeout=30)
            await wait_for_runners(alice, {alice_id, "runner_bob_0"})
            assert [row["runner_id"] for row in await listing(alice, tag="replacement")] == [
                alice_id,
                "runner_bob_0",
            ]
            assert await wait_for_runners(bob, set(foreign) - {"runner_bob_0"}) == [
                runner_id for runner_id in bob_order if runner_id != "runner_bob_0"
            ]

            await replacement.close()
            await wait_for_runners(alice, {alice_id})
            await alice_socket.close()
            await wait_for_runners(alice, set())
            assert await listing(alice, tag="disconnected") == []
    finally:
        await asyncio.gather(*readers)


def test_runner_listing_cost_depends_only_on_visible_connections(
    tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    assert Path(registry.__file__).resolve() == (
        _REPO_ROOT / "omnigent/runner/transports/ws_tunnel/registry.py"
    )
    with isolated_local_server(
        tmp_path,
        bootstrap=_SERVER_BOOTSTRAP,
        cwd=_REPO_ROOT,
        env={"OMNIGENT_LOCAL_SINGLE_USER": "0", "OMNIGENT_SKIP_WEB_UI": "true"},
    ) as base_url:
        asyncio.run(_exercise_runner_listing(base_url))

    probes = {
        entry["tag"]: entry
        for line in (tmp_path / "server.log").read_text().splitlines()
        if line.startswith(_PROBE_PREFIX)
        for entry in [json.loads(line.removeprefix(_PROBE_PREFIX))]
    }
    tags = [f"connections_{total}" for total in (1, 9, 33, 65)]
    lookups = [probes[tag]["lookups"] for tag in tags]
    candidates = [probes[tag]["candidates"] for tag in tags]
    record_property("runner_list_lookups", json.dumps(lookups))
    record_property("runner_list_candidates", json.dumps(candidates))
    assert lookups == [1, 1, 1, 1]
    assert candidates == [1, 1, 1, 1]
    assert probes["replacement"] == {"tag": "replacement", "lookups": 2, "candidates": 2}
    assert probes["disconnected"] == {"tag": "disconnected", "lookups": 0, "candidates": 0}
