"""E2E: an operator sheds one traffic class at runtime while others keep working.

During an incident the server needs a way to turn away low-priority traffic
(scripts and SDKs first) while people's clients and the runners that drive
sessions keep working, without a deploy or restart.

Against a real ``omnigent server`` configured with
``traffic_shed.override_file``, writing ``automated`` to that file must, within
a few seconds and without a restart:

1. answer SDK requests with ``429``, ``Retry-After`` and a ``load_shed`` body
   naming the class, while browser and runner requests still succeed;
2. close SDK WebSockets with ``1013`` and a ``load_shed`` reason, while a
   browser's WebSocket still works;

and emptying the file must restore SDK traffic.

Runs without an LLM::

    .venv/bin/python -m pytest tests/e2e/test_traffic_shed_e2e.py -v
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tests._helpers.live_server import isolated_local_server

_RETRY_AFTER_S = 7
_SWITCH_WAIT_S = 10.0
_BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
_SDK = "omnigent-client/0.25.0 python-httpx/0.28.1"
_RUNNER = "omnigent-runner/0.25.0 python-httpx/0.28.1"


@dataclass
class _Server:
    base_url: str
    override_file: Path
    session_id: str

    def shed(self, *classes: str) -> None:
        self.override_file.write_text("".join(f"{name}\n" for name in classes))

    def get_session(self, user_agent: str) -> httpx.Response:
        return httpx.get(
            f"{self.base_url}/v1/sessions/{self.session_id}",
            headers={"User-Agent": user_agent},
            timeout=30.0,
            trust_env=False,
        )


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + _SWITCH_WAIT_S
    while not condition():
        assert time.monotonic() < deadline, f"{what} within {_SWITCH_WAIT_S:.0f} s"
        time.sleep(0.25)


@pytest.fixture(scope="module")
def shed_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Server]:
    root = tmp_path_factory.mktemp("traffic-shed")
    override_file = root / "shed"
    override_file.write_text("")
    config = root / "server.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "traffic_shed": {
                    "override_file": str(override_file),
                    "retry_after_s": _RETRY_AFTER_S,
                }
            }
        )
    )
    with isolated_local_server(root / "server", extra_args=["--config", str(config)]) as base_url:
        with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
            headers = {"User-Agent": _BROWSER}
            agents = client.get("/v1/agents", headers=headers).raise_for_status().json()["data"]
            created = client.post(
                "/v1/sessions", json={"agent_id": agents[0]["id"]}, headers=headers
            )
            created.raise_for_status()
        server = _Server(base_url, override_file, created.json()["id"])
        yield server
        server.shed()


def test_shedding_automated_traffic_answers_sdk_requests_with_429(shed_server: _Server) -> None:
    assert shed_server.get_session(_SDK).status_code == 200

    shed_server.shed("automated")
    _wait_for(
        lambda: shed_server.get_session(_SDK).status_code == 429,
        "an SDK request should be shed after the override file named 'automated'",
    )
    shed = shed_server.get_session(_SDK)
    assert shed.status_code == 429
    assert shed.headers["retry-after"] == str(_RETRY_AFTER_S)
    error = shed.json()["error"]
    assert error["code"] == "load_shed"
    assert error["limit"] == {
        "name": "automated",
        "scope": "class",
        "retry_after_s": _RETRY_AFTER_S,
    }
    # People's clients and the runners that drive sessions keep working.
    assert shed_server.get_session(_BROWSER).status_code == 200
    assert shed_server.get_session(_RUNNER).status_code == 200

    shed_server.shed()
    _wait_for(
        lambda: shed_server.get_session(_SDK).status_code == 200,
        "SDK requests should be served again after the override file was emptied",
    )


def _updates_url(base_url: str) -> str:
    return base_url.replace("http://", "ws://", 1) + "/v1/sessions/updates"


def _snapshot_ids(user_agent: str, server: _Server) -> list[str]:
    """Open sessions/updates as *user_agent*, watch the session, return its snapshot ids."""
    with connect(
        _updates_url(server.base_url),
        origin=server.base_url,  # type: ignore[arg-type]
        user_agent_header=user_agent,
        open_timeout=30,
    ) as ws:
        ws.send(json.dumps({"type": "watch", "session_ids": [server.session_id]}))
        while True:
            frame = json.loads(ws.recv(timeout=15))
            if frame.get("type") == "snapshot":
                return [item["id"] for item in frame["items"]]


def _sdk_socket_close(server: _Server) -> tuple[int, str] | None:
    """The close code and reason an SDK sessions/updates socket gets, or ``None`` if it works."""
    try:
        _snapshot_ids(_SDK, server)
    except ConnectionClosed as closed:
        if closed.rcvd is not None:
            return closed.rcvd.code, closed.rcvd.reason
        raise
    return None


def test_shedding_automated_traffic_closes_sdk_websockets(shed_server: _Server) -> None:
    assert _sdk_socket_close(shed_server) is None

    shed_server.shed("automated")
    closes: list[tuple[int, str] | None] = []
    _wait_for(
        lambda: closes.append(_sdk_socket_close(shed_server)) or closes[-1] is not None,
        "an SDK WebSocket should be shed after the override file named 'automated'",
    )
    code, reason = closes[-1]  # type: ignore[misc]
    assert code == 1013
    assert json.loads(reason) == {
        "code": "load_shed",
        "limit": "automated",
        "retry_after_s": _RETRY_AFTER_S,
    }
    # A browser's socket is untouched.
    assert _snapshot_ids(_BROWSER, shed_server) == [shed_server.session_id]

    shed_server.shed()
    _wait_for(
        lambda: _sdk_socket_close(shed_server) is None,
        "SDK WebSockets should work again after the override file was emptied",
    )
