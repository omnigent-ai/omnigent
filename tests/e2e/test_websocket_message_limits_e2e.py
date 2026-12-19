"""E2E: configured WebSocket message limits close a flooding connection.

One ``/v1/sessions/updates`` connection can send ``watch`` frames as fast as
its socket allows, and the server re-reads every watched session row for each
one, so a single tab or script can keep the server and its database busy for
everyone. Upstream request limiters only see the upgrade.

Against a real ``omnigent server`` configured with
``traffic_limits.websocket.sessions_updates`` these tests check that:

1. a connection that floods ``watch`` frames is closed with ``1013`` and a JSON
   reason naming the limit, after about its burst of snapshots, while a
   normal connection opened alongside it keeps working;
2. a connection that sends an oversized frame is closed with ``1009``.

Runs without an LLM::

    .venv/bin/python -m pytest tests/e2e/test_websocket_message_limits_e2e.py -v
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from tests._helpers.live_server import isolated_local_server

_BURST = 10
_RATE = 1.0
_FLOOD_FRAMES = 100
_MAX_MESSAGE_BYTES = 65_536
_CLOSE_WAIT_S = 15.0


def _write_config(path: Path) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "traffic_limits": {
                    "websocket": {
                        "sessions_updates": {
                            "max_message_bytes": _MAX_MESSAGE_BYTES,
                            "messages_per_second": _RATE,
                            "burst": _BURST,
                        }
                    }
                }
            }
        )
    )
    return path


def _create_sessions(client: httpx.Client, count: int) -> list[str]:
    agents = client.get("/v1/agents").raise_for_status().json()["data"]
    assert agents, "the server should register its built-in agents"
    session_ids = []
    for _ in range(count):
        created = client.post("/v1/sessions", json={"agent_id": agents[0]["id"]})
        created.raise_for_status()
        session_ids.append(created.json()["id"])
    return session_ids


def _open_updates(base_url: str) -> ClientConnection:
    return connect(
        base_url.replace("http://", "ws://", 1) + "/v1/sessions/updates",
        origin=base_url,  # type: ignore[arg-type]
        max_size=None,
        open_timeout=30,
    )


def _watch(session_ids: list[str]) -> str:
    return json.dumps({"type": "watch", "session_ids": session_ids})


def _snapshot_ids(ws: ClientConnection, timeout: float = 10.0) -> list[str]:
    """Return the session ids in the next snapshot frame, skipping other frames."""
    deadline = time.monotonic() + timeout
    while True:
        frame = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
        if frame.get("type") == "snapshot":
            return [item["id"] for item in frame["items"]]


def _send_all(ws: ClientConnection, frames: list[str]) -> None:
    """Send *frames*, stopping early if the server has already closed *ws*."""
    for frame in frames:
        try:
            ws.send(frame)
        except ConnectionClosed:
            return


def _drain_until_closed(ws: ClientConnection) -> tuple[int, ConnectionClosed | None]:
    """Count snapshot frames until the server closes *ws* or the wait runs out."""
    snapshots = 0
    deadline = time.monotonic() + _CLOSE_WAIT_S
    while time.monotonic() < deadline:
        try:
            frame = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
        except TimeoutError:
            break
        except ConnectionClosed as closed:
            return snapshots, closed
        if frame.get("type") == "snapshot":
            snapshots += 1
    return snapshots, None


@pytest.fixture(scope="module")
def limited_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, list[str]]]:
    """A real server with ``sessions_updates`` limits and three sessions to watch."""
    root = tmp_path_factory.mktemp("ws-limits")
    config = _write_config(root / "server.yaml")
    with isolated_local_server(root / "server", extra_args=["--config", str(config)]) as base_url:
        with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
            session_ids = _create_sessions(client, 3)
        yield base_url, session_ids


def test_flooding_connection_is_closed_after_its_burst(
    limited_server: tuple[str, list[str]],
) -> None:
    base_url, session_ids = limited_server
    # A normal client first: one watch, one snapshot of real rows.
    with _open_updates(base_url) as normal:
        normal.send(_watch(session_ids))
        assert sorted(_snapshot_ids(normal)) == sorted(session_ids)

        with _open_updates(base_url) as flooder:
            started = time.monotonic()
            _send_all(flooder, [_watch(session_ids)] * _FLOOD_FRAMES)
            snapshots, closed = _drain_until_closed(flooder)
            elapsed = time.monotonic() - started
        assert closed is not None and closed.rcvd is not None, (
            f"the server never closed the flooding connection; it served {snapshots} "
            f"snapshots for {_FLOOD_FRAMES} watch frames"
        )
        assert closed.rcvd.code == 1013
        reason = json.loads(closed.rcvd.reason)
        assert reason["code"] == "rate_limited"
        assert reason["limit"] == "ws_messages"
        assert isinstance(reason["retry_after_s"], int) and reason["retry_after_s"] >= 1
        # The bucket refills while the server works through the burst.
        allowed = _BURST + math.ceil(elapsed * _RATE) + 1
        assert snapshots <= allowed, f"served {snapshots} snapshots; at most {allowed} allowed"

        # The normal connection was untouched by the flooder's close.
        normal.send(_watch(session_ids[:1]))
        assert _snapshot_ids(normal) == session_ids[:1]


def test_oversized_frame_closes_connection(limited_server: tuple[str, list[str]]) -> None:
    base_url, _ = limited_server
    oversized = _watch([f"{index:032x}" for index in range(6_000)])
    assert len(oversized) > _MAX_MESSAGE_BYTES
    with _open_updates(base_url) as sender:
        _send_all(sender, [oversized])
        snapshots, closed = _drain_until_closed(sender)
    assert closed is not None and closed.rcvd is not None, (
        f"the server never closed the connection that sent a {len(oversized)}-byte frame; "
        f"it served {snapshots} snapshots"
    )
    assert closed.rcvd.code == 1009
    assert json.loads(closed.rcvd.reason) == {
        "code": "message_too_big",
        "limit": "ws_message_bytes",
        "max_bytes": _MAX_MESSAGE_BYTES,
    }
    assert snapshots == 0
