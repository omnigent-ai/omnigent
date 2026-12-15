"""Unit tests for shedding traffic by class."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

import omnigent.server.traffic_shed as traffic_shed
from omnigent.server.traffic_shed import (
    NO_SHEDDING,
    TRAFFIC_CLASSES,
    TrafficShedMiddleware,
    TrafficShedPolicy,
    traffic_class,
    traffic_shed_from_config,
)

BROWSER = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
SDK = "omnigent-client/0.25.0 python-httpx/0.28.1"
RUNNER = "omnigent-runner/0.25.0 python-httpx/0.28.1"
HOST = "omnigent-host/0.25.0 python-httpx/0.28.1"
CLI = "omnigent-cli/0.25.0 python-httpx/0.28.1"


def _scope(
    path: str,
    *,
    method: str = "GET",
    user_agent: str | None = BROWSER,
    query: bytes = b"",
    kind: str = "http",
    client: str | None = None,
    origin: str | None = None,
) -> dict[str, object]:
    headers = []
    if user_agent is not None:
        headers.append((b"user-agent", user_agent.encode()))
    if client is not None:
        headers.append((b"x-omnigent-client", client.encode()))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope: dict[str, object] = {
        "type": kind,
        "path": path,
        "root_path": "",
        "query_string": query,
        "headers": headers,
    }
    if kind == "http":
        scope["method"] = method
    return scope


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (_scope("/health"), None),
        (_scope("/assets/index.js"), None),
        (_scope("/v1/info", user_agent=SDK), None),
        (_scope("/v1/runners/r1/tunnel", kind="websocket", user_agent=None), "control"),
        (_scope("/v1/hosts/h1/tunnel", kind="websocket", user_agent=None), "control"),
        (_scope("/v1/sessions/s1/events", method="POST", user_agent=RUNNER), "control"),
        (_scope("/v1/hosts", user_agent=HOST), "control"),
        (_scope("/v1/sessions/s1/events", method="POST"), "interactive_write"),
        (_scope("/v1/sessions", method="POST", user_agent=CLI), "interactive_write"),
        (_scope("/v1/sessions/s1"), "interactive_read"),
        (_scope("/v1/sessions"), "interactive_read"),
        (_scope("/v1/sessions/updates", kind="websocket"), "interactive_read"),
        (_scope("/v1/sessions", query=b"limit=20&search_query=hello"), "background"),
        (_scope("/v1/sessions", query=b"search%5fquery=hello"), "background"),
        (_scope("/v1/sessions", query=b"%73earch_query=hello"), "background"),
        (_scope("/v1/sessions", query=b"unrelated=search_query=hello"), "interactive_read"),
        (_scope("/v1/sessions", query=b"search_query="), "interactive_read"),
        (_scope("/v1/sessions", query=b"search_query=a&search_query="), "interactive_read"),
        # Over the parse bound: a long query that could name it counts as a search.
        (_scope("/v1/sessions", query=b"limit=20&x=" + b"%41" * 1400), "background"),
        (_scope("/v1/sessions", query=b"limit=20&x=" + b"a" * 5000), "interactive_read"),
        (
            _scope("/v1/sessions/s1/hooks/permission-request", method="POST", user_agent=SDK),
            "control",
        ),
        (_scope("/v1/sessions/s1/policies/evaluate", method="POST", user_agent=None), "control"),
        (_scope("/v1/sessions/s1/elicitations/e1", method="POST"), "control"),
        (
            _scope("/v1/runners/r1/token", method="POST", user_agent="python-httpx/0.28.1"),
            "control",
        ),
        (_scope("/v1/sessions/s1/child_sessions"), "background"),
        (_scope("/v1/sessions/s1", user_agent=SDK), "automated"),
        (_scope("/v1/sessions/s1", user_agent="curl/8.5.0"), "automated"),
        (_scope("/v1/sessions/s1", user_agent=None), "automated"),
        (_scope("/v1/sessions/updates", kind="websocket", user_agent=SDK), "automated"),
        (_scope("/v1/sessions/s1", user_agent=SDK, client="web"), "interactive_read"),
        # Runners and hosts from before component User-Agents: bare httpx + internal Origin.
        (
            _scope(
                "/v1/sessions/s1/agent/contents",
                user_agent="python-httpx/0.27.2",
                origin="omnigent://internal",
            ),
            "control",
        ),
        (_scope("/v1/sessions/s1", user_agent=None, origin="omnigent://internal"), "control"),
        # The SDK sends the internal Origin too, but names itself, so it stays automated.
        (_scope("/v1/sessions/s1", user_agent=SDK, origin="omnigent://internal"), "automated"),
        (
            _scope("/v1/sessions/s1", user_agent=BROWSER, origin="omnigent://internal"),
            "interactive_read",
        ),
        (
            _scope("/v1/sessions/s1", user_agent="curl/8.5.0", origin="https://example.com"),
            "automated",
        ),
    ],
)
def test_traffic_class(scope: dict[str, object], expected: str | None) -> None:
    assert traffic_class(scope) == expected


def test_traffic_class_strips_the_mount_prefix() -> None:
    scope = _scope("/api/v1/sessions/s1", user_agent=SDK)
    scope["root_path"] = "/api"
    assert traffic_class(scope) == "automated"


def test_config_without_block_installs_nothing() -> None:
    assert traffic_shed_from_config({}) is None


def test_config_static_classes() -> None:
    source = traffic_shed_from_config(
        {"traffic_shed": {"classes": ["Background", "automated"], "retry_after_s": 60}}
    )
    assert source == TrafficShedPolicy(
        classes=frozenset({"background", "automated"}), retry_after_s=60
    )


@pytest.mark.parametrize(
    ("block", "hints"),
    [
        pytest.param(
            {},
            {
                "control": 30,
                "interactive_write": 10,
                "interactive_read": 10,
                "automated": 30,
                "background": 30,
            },
            id="default",
        ),
        pytest.param({"retry_after_s": 45}, dict.fromkeys(TRAFFIC_CLASSES, 45), id="explicit"),
    ],
)
def test_config_hint_per_class(block: dict[str, object], hints: dict[str, int]) -> None:
    policy = traffic_shed_from_config({"traffic_shed": block})
    assert isinstance(policy, TrafficShedPolicy)
    assert {traffic: policy.retry_after_for(traffic) for traffic in TRAFFIC_CLASSES} == hints


@pytest.mark.parametrize(
    "block",
    [
        None,
        "background",
        {"classes": None},
        {"classes": False},
        {"classes": "background"},
        {"classes": ["everything"]},
        {"retry_after_s": None},
        {"retry_after_s": 0},
        {"retry_after_s": 2.5},
        {"retry_after_s": True},
        {"override_file": ""},
    ],
)
def test_config_rejects_invalid_blocks(block: object) -> None:
    with pytest.raises(ValueError):
        traffic_shed_from_config({"traffic_shed": block})


class _Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(traffic_shed, "_monotonic", fake)
    return fake


def _write(path: Path, text: str, mtime_ns: int) -> None:
    path.write_text(text)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _checked(source: object) -> TrafficShedPolicy:
    """Run any due override-file check, as the middleware does, then read the policy."""
    assert isinstance(source, traffic_shed._OverrideFileSource)
    asyncio.run(source.refresh())
    return source()


def test_override_file_adds_classes_and_is_checked_at_most_once_a_second(
    tmp_path: Path, clock: _Clock
) -> None:
    override = tmp_path / "shed"
    source = traffic_shed_from_config(
        {"traffic_shed": {"classes": ["background"], "override_file": str(override)}}
    )
    assert callable(source)
    assert _checked(source).classes == {"background"}  # no file yet

    _write(override, "automated  # scripts first\n\nnot-a-class\n", 1_000)
    assert _checked(source).classes == {"background"}  # inside the check interval
    clock.now += 1.0
    assert _checked(source).classes == {"background", "automated"}

    _write(override, "", 2_000)
    clock.now += 1.0
    assert _checked(source).classes == {"background"}

    override.unlink()
    clock.now += 1.0
    assert _checked(source).classes == {"background"}


def test_unreadable_override_revision_is_retried(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config({"traffic_shed": {"override_file": str(override)}})
    assert callable(source)
    assert _checked(source).classes == {"automated"}

    # The operator empties the file while it is briefly unreadable.
    _write(override, "", 2_000)
    original = Path.open
    unreadable = {"on": True}

    def flaky_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if unreadable["on"]:
            raise PermissionError("busy")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    clock.now += 1.0
    assert _checked(source).classes == {"automated"}  # keeps the last good policy
    unreadable["on"] = False
    clock.now += 1.0
    assert _checked(source).classes == frozenset()  # retried without another mtime change


def test_undecodable_override_revision_keeps_the_last_good_policy(
    tmp_path: Path, clock: _Clock
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config(
        {"traffic_shed": {"classes": ["background"], "override_file": str(override)}}
    )
    assert callable(source)
    assert _checked(source).classes == {"background", "automated"}
    override.write_bytes(b"\xff\xfe not utf-8")
    os.utime(override, ns=(2_000, 2_000))
    clock.now += 1.0
    assert _checked(source).classes == {"background", "automated"}
    _write(override, "", 3_000)
    clock.now += 1.0
    assert _checked(source).classes == {"background"}


def test_override_file_is_not_reread_while_unchanged(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config({"traffic_shed": {"override_file": str(override)}})
    assert callable(source)
    assert _checked(source).classes == {"automated"}
    reads: list[Path] = []
    original = Path.open

    def counting_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    for _ in range(3):
        clock.now += 1.0
        assert _checked(source).classes == {"automated"}
    assert reads == []


def test_override_file_is_checked_in_a_worker_thread(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config({"traffic_shed": {"override_file": str(override)}})
    assert isinstance(source, traffic_shed._OverrideFileSource)
    io_threads: list[threading.Thread] = []
    original_stat, original_open = Path.stat, Path.open

    def recording_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == override:
            io_threads.append(threading.current_thread())
        return original_stat(path, *args, **kwargs)

    def recording_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        io_threads.append(threading.current_thread())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", recording_stat)
    monkeypatch.setattr(Path, "open", recording_open)
    assert source().classes == frozenset()  # calling the source does no I/O
    assert io_threads == []

    async def refresh_from_the_loop() -> threading.Thread:
        await source.refresh()
        return threading.current_thread()

    loop_thread = asyncio.run(refresh_from_the_loop())
    assert source().classes == {"automated"}
    assert len(io_threads) == 2  # one stat, one read
    assert all(thread is not loop_thread for thread in io_threads)


def test_oversized_override_revision_keeps_the_last_good_policy(
    tmp_path: Path, clock: _Clock
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config({"traffic_shed": {"override_file": str(override)}})
    assert _checked(source).classes == {"automated"}
    _write(override, "background\n" + "#" * traffic_shed._MAX_OVERRIDE_BYTES, 2_000)
    clock.now += 1.0
    assert _checked(source).classes == {"automated"}
    _write(override, "background\n", 3_000)
    clock.now += 1.0
    assert _checked(source).classes == {"background"}


def test_exempt_requests_never_wait_on_the_override_check(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "shed"
    _write(override, "automated\n", 1_000)
    source = traffic_shed_from_config({"traffic_shed": {"override_file": str(override)}})
    assert isinstance(source, traffic_shed._OverrideFileSource)
    checks: list[None] = []
    monkeypatch.setattr(source, "_check", lambda: checks.append(None))
    with _client(source) as client:
        client.get("/v1/info")
        assert checks == []
        client.get("/v1/sessions/s1", headers={"User-Agent": SDK})
        assert len(checks) == 1


def _client(source: object) -> TestClient:
    async def session(_request: object) -> PlainTextResponse:
        return PlainTextResponse("served")

    async def updates(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("served")
        await websocket.close()

    app = Starlette(
        routes=[
            Route("/v1/sessions/{session_id}", session),
            WebSocketRoute("/v1/sessions/updates", updates),
        ]
    )
    app.add_middleware(TrafficShedMiddleware, source=source)
    return TestClient(app)


def test_shed_http_request_gets_429_with_retry_after() -> None:
    client = _client(TrafficShedPolicy(classes=frozenset({"automated"}), retry_after_s=12))
    response = client.get("/v1/sessions/s1", headers={"User-Agent": SDK})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "12"
    error = response.json()["error"]
    assert error["code"] == "load_shed"
    assert error["limit"] == {"name": "automated", "scope": "class", "retry_after_s": 12}
    assert client.get("/v1/sessions/s1", headers={"User-Agent": BROWSER}).text == "served"


def test_default_hint_is_shorter_for_people_than_for_scripts() -> None:
    client = _client(TrafficShedPolicy(classes=frozenset({"interactive_write", "automated"})))
    write = client.patch("/v1/sessions/s1", headers={"User-Agent": BROWSER})
    assert (write.status_code, write.headers["retry-after"]) == (429, "10")
    assert write.json()["error"]["limit"]["retry_after_s"] == 10
    script = client.get("/v1/sessions/s1", headers={"User-Agent": SDK})
    assert (script.status_code, script.headers["retry-after"]) == (429, "30")


def test_shed_websocket_is_closed_with_try_again_later() -> None:
    client = _client(TrafficShedPolicy(classes=frozenset({"automated"}), retry_after_s=12))
    with client.websocket_connect("/v1/sessions/updates", headers={"User-Agent": SDK}) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 1013
    assert json.loads(closed.value.reason) == {
        "code": "load_shed",
        "limit": "automated",
        "retry_after_s": 12,
    }
    with client.websocket_connect("/v1/sessions/updates", headers={"User-Agent": BROWSER}) as ws:
        assert ws.receive_text() == "served"


def test_callable_source_applies_on_the_next_request() -> None:
    current = {"policy": NO_SHEDDING}
    client = _client(lambda: current["policy"])
    assert client.get("/v1/sessions/s1", headers={"User-Agent": SDK}).status_code == 200
    current["policy"] = TrafficShedPolicy(classes=frozenset({"automated"}))
    assert client.get("/v1/sessions/s1", headers={"User-Agent": SDK}).status_code == 429
    current["policy"] = NO_SHEDDING
    assert client.get("/v1/sessions/s1", headers={"User-Agent": SDK}).status_code == 200


def test_failing_source_sheds_nothing() -> None:
    def broken() -> TrafficShedPolicy:
        raise RuntimeError("flag service down")

    client = _client(broken)
    assert client.get("/v1/sessions/s1", headers={"User-Agent": SDK}).text == "served"
