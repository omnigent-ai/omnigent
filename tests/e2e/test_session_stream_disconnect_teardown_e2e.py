"""E2E: closing a tab tears its session stream down promptly, with nothing left behind.

Each open tab holds a ``GET /v1/sessions/{id}/stream``. When the tab goes away,
the server must notice on its own (nothing is sent to say goodbye), end that
stream and release what it registered: its ``session_stream`` subscriber slot
and its presence connection. That has to happen whether or not events are
flowing to the tab, under both uvicorn HTTP implementations, and when the
server runs as one process or as the two-process plane pair.

The server is real, with multi-user header auth so presence is tracked. Alice
has two tabs on one session: a backgrounded one (``idle=true``) and an active
one. The test drops the active tab's socket, then checks through the API:
- presence on the remaining tab flips Alice back to idle, which happens only
  once the closed tab's connection is deregistered;
- ``POST /v1/sessions/{id}/ui/open-file`` reaches exactly one subscriber;
- the remaining tab still receives events, and closing it leaves none.
In the streaming variant the session publishes an event every 20 ms throughout.

Run: uv run --no-sync pytest tests/e2e/test_session_stream_disconnect_teardown_e2e.py -v -s
"""

from __future__ import annotations

import json
import shutil
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server

_REPO = Path(__file__).resolve().parents[2]
# Selects uvicorn's HTTP implementation for a single-process server and
# records the protocol class that actually served, as evidence.
_UVICORN_HTTP_BOOTSTRAP = """
import os

import uvicorn

_HTTP = os.environ["E2E_UVICORN_HTTP"]
_USED_FILE = os.environ["E2E_UVICORN_HTTP_USED_FILE"]
_init = uvicorn.Config.__init__
_load = uvicorn.Config.load


def _with_http(self, *args, **kwargs):
    kwargs["http"] = _HTTP
    _init(self, *args, **kwargs)


def _load_and_record(self):
    _load(self)
    with open(_USED_FILE, "a") as used:
        used.write(self.http_protocol_class.__name__ + "\\n")


uvicorn.Config.__init__ = _with_http
uvicorn.Config.load = _load_and_record

from omnigent.cli import main

main()
"""
_ALICE = "alice@example.test"
# Well under the 15 s idle heartbeat, so an idle tab's teardown can't be
# waiting for the next event; healthy teardown takes tens of milliseconds.
_TEARDOWN_TIMEOUT_S = 5.0
_EVENT_INTERVAL_S = 0.02


class _Tab:
    """One tab's session stream over a raw socket, so the test can drop it at any moment."""

    def __init__(self, base_url: str, session_id: str, *, idle: bool) -> None:
        host, port = base_url.removeprefix("http://").rsplit(":", 1)
        self.events: list[tuple[float, str, dict[str, Any]]] = []
        self._changed = threading.Condition()
        self._sock = socket.create_connection((host, int(port)), timeout=30)
        self._sock.settimeout(None)
        query = "?idle=true" if idle else ""
        self._sock.sendall(
            f"GET /v1/sessions/{session_id}/stream{query} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\nX-Forwarded-Email: {_ALICE}\r\n"
            "Accept: text/event-stream\r\n\r\n".encode()
        )
        self._thread = threading.Thread(target=self._read, name="tab", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        pending, event = b"", None
        try:
            while data := self._sock.recv(65536):
                pending += data
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    line = raw.rstrip(b"\r").decode(errors="replace")
                    if line.startswith("event: "):
                        event = line.removeprefix("event: ")
                    elif line.startswith("data: ") and event is not None:
                        try:
                            payload = json.loads(line.removeprefix("data: "))
                        except ValueError:
                            payload = {}
                        with self._changed:
                            self.events.append((time.monotonic(), event, payload))
                            self._changed.notify_all()
                        event = None
        except OSError:
            pass

    def wait_for(
        self,
        matches: Callable[[str, dict[str, Any]], bool],
        *,
        after: float = 0.0,
        timeout: float = 30.0,
    ) -> float:
        """Return when a matching event arrived at or after ``after``."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                for at, event, payload in self.events:
                    if at >= after and matches(event, payload):
                        return at
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"no matching event in {timeout}s; got {self.count()} events"
                self._changed.wait(remaining)

    def count(self, event_type: str | None = None) -> int:
        with self._changed:
            return sum(1 for _, event, _ in self.events if event_type in (None, event))

    def close(self) -> None:
        with suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


def _alice_idle(idle: bool) -> Callable[[str, dict[str, Any]], bool]:
    def matches(event: str, payload: dict[str, Any]) -> bool:
        viewers = payload.get("viewers") or []
        return event == "session.presence" and [(v["user_id"], v["idle"]) for v in viewers] == [
            (_ALICE, idle)
        ]

    return matches


@contextmanager
def _server(tmp_path: Path, serving: str) -> Iterator[tuple[str, Path | None]]:
    env: dict[str, str | None] = {"OMNIGENT_LOCAL_SINGLE_USER": "0"}
    if serving == "two-process":
        # The plane pair's Unix sockets live under the data dir, and a socket
        # path must stay under 108 bytes, so give this server a short root.
        root = Path(tempfile.mkdtemp(prefix="sst-", dir="/tmp"))
        try:
            with isolated_local_server(
                root / "s", env=env, extra_args=["--two-process"], cwd=_REPO
            ) as base_url:
                yield base_url, None
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return
    used = tmp_path / "uvicorn-http-used"
    env |= {"E2E_UVICORN_HTTP": serving, "E2E_UVICORN_HTTP_USED_FILE": str(used)}
    with isolated_local_server(
        tmp_path / "server", env=env, bootstrap=_UVICORN_HTTP_BOOTSTRAP, cwd=_REPO
    ) as base_url:
        yield base_url, used


@pytest.mark.parametrize("traffic", ["idle", "streaming"])
@pytest.mark.parametrize("serving", ["httptools", "h11", "two-process"])
def test_closed_tab_tears_down_its_stream(tmp_path: Path, serving: str, traffic: str) -> None:
    with (
        _server(tmp_path, serving) as (base_url, http_used),
        httpx.Client(
            base_url=base_url, headers={"X-Forwarded-Email": _ALICE}, trust_env=False, timeout=30
        ) as client,
    ):
        imported = client.post(
            "/v1/imports",
            json={
                "source": "claude",
                "external_session_id": f"teardown-{uuid.uuid4().hex}",
                "items": [
                    {
                        "type": "message",
                        "response_id": "turn-0",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "hi"}],
                        },
                    }
                ],
            },
        )
        imported.raise_for_status()
        session_id = imported.json()["session_id"]

        def open_file() -> int:
            response = client.post(
                f"/v1/sessions/{session_id}/ui/open-file", json={"path": "README.md"}
            )
            assert response.status_code == 202, response.text
            return int(response.json()["subscribers"])

        def wait_for_subscribers(expected: int) -> None:
            deadline = time.monotonic() + _TEARDOWN_TIMEOUT_S
            while (seen := open_file()) != expected:
                assert time.monotonic() < deadline, f"{seen} subscribers, expected {expected}"
                time.sleep(0.02)

        background = _Tab(base_url, session_id, idle=True)
        active: _Tab | None = None
        stop_events = threading.Event()
        publisher: threading.Thread | None = None
        try:
            background.wait_for(_alice_idle(True))
            connected_at = time.monotonic()
            active = _Tab(base_url, session_id, idle=False)
            active.wait_for(lambda event, _: event == "session.heartbeat")
            # Alice counts as active while the active tab is registered.
            background.wait_for(_alice_idle(False), after=connected_at)
            assert open_file() == 2
            if traffic == "streaming":

                def publish() -> None:
                    with httpx.Client(
                        base_url=base_url, headers={"X-Forwarded-Email": _ALICE}, trust_env=False
                    ) as events_client:
                        while not stop_events.wait(_EVENT_INTERVAL_S):
                            events_client.post(
                                f"/v1/sessions/{session_id}/ui/open-file", json={"path": "a.txt"}
                            )

                publisher = threading.Thread(target=publish, name="publisher", daemon=True)
                publisher.start()
                before = active.count("ui.open_file")
                active.wait_for(
                    lambda event, _: (
                        event == "ui.open_file" and active.count("ui.open_file") >= before + 5
                    )
                )

            closed_at = time.monotonic()
            active.close()
            # Alice is idle again only once the closed tab's connection is gone.
            presence_left_at = background.wait_for(
                _alice_idle(True), after=closed_at, timeout=_TEARDOWN_TIMEOUT_S
            )
            wait_for_subscribers(1)
            slot_released_s = time.monotonic() - closed_at
            stop_events.set()
            if publisher is not None:
                publisher.join(timeout=10)

            # The remaining tab still streams.
            seen = background.count("ui.open_file")
            open_file()
            background.wait_for(
                lambda event, _: (
                    event == "ui.open_file" and background.count("ui.open_file") > seen
                )
            )
        finally:
            stop_events.set()
            if active is not None:
                active.close()
            background.close()
        # Closing the last tab leaves no subscriber either.
        wait_for_subscribers(0)
        served_by = http_used.read_text().split() if http_used is not None else ["two-process"]

    print(
        json.dumps(
            {
                "serving": serving,
                "served_by": served_by,
                "traffic": traffic,
                "events_to_closed_tab": active.count() if active is not None else 0,
                "presence_left_s": round(presence_left_at - closed_at, 3),
                "subscriber_released_s": round(slot_released_s, 3),
            }
        )
    )
    if serving != "two-process":
        expected = {"httptools": "HttpToolsProtocol", "h11": "H11Protocol"}[serving]
        assert expected in served_by, served_by
