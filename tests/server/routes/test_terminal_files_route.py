"""Sending a file to a session's terminal: owner only, headers first, bytes held only in memory."""

from __future__ import annotations

import asyncio
import json
import math
import re
import stat
import tracemalloc
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from omnigent.runner.app import create_runner_app
from omnigent.runtime import set_runner_router
from omnigent.server import terminal_file_upload
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.terminal_file_upload import UploadSlots
from omnigent.terminals import TerminalRegistry, file_staging
from omnigent.terminals.file_names import TERMINAL_FILE_MAX_BYTES
from omnigent.terminals.file_staging import STAGING_DIRNAME
from omnigent.util.tunnel_limits import RUNNER_TUNNEL_MAX_MESSAGE_BYTES
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.runner.helpers import NullServerClient, make_test_terminal_instance
from tests.server.routes.test_session_resources import (
    _ConversationStore,
    _RoutedRunner,
    _sessions_app,
    runner_globals_reset,  # noqa: F401 - a fixture
)
from tests.server.routes.test_shell_permission_gate import _StubPermissionStore

SESSION = "79b22ebd2309e48fdeb450c65611d51b"
OTHER_SESSION = "5d29bee4350489d66feafecfebd94a97"
TERMINAL = "terminal_bash_s1"
OWNER = "owner@example.com"
FILES = f"/v1/sessions/{SESSION}/resources/terminals/{TERMINAL}/files"


class _Router:
    """Routes every session to one runner client."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    def client_for_session_resources(self, session_id: str, **_: object) -> _RoutedRunner:
        return _RoutedRunner(self.client)  # type: ignore[arg-type]

    client_for_session_control = client_for_session_resources


def _app(*, enabled: bool = True, permissions: _StubPermissionStore | None = None) -> FastAPI:
    options: dict[str, Any] = {}
    if permissions is not None:
        options.update(
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            permission_store=permissions,
        )
    app = _sessions_app(_ConversationStore(), **options)
    app.state.feature_flags = FeatureFlags(
        enabled_features=frozenset({Feature.TERMINAL_FILE_UPLOAD}) if enabled else frozenset()
    )
    return app


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "data"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(directory))
    monkeypatch.setattr(file_staging, "_process_staging", None)
    monkeypatch.setattr(terminal_file_upload, "_slots", None)
    return directory


@pytest.fixture
async def runner(
    runner_globals_reset: None,  # noqa: F811
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[list[httpx.Request]]:
    """A real runner app with one terminal in SESSION and one in OTHER_SESSION."""
    from omnigent.runtime import _globals

    del runner_globals_reset, data_dir
    # The runner app installs its registry process-wide; put the previous one back after.
    monkeypatch.setattr(_globals, "_terminal_registry", _globals._terminal_registry)
    registry = TerminalRegistry(conversation_link_base_url="http://127.0.0.1:8000")
    for session, name in ((SESSION, "bash"), (OTHER_SESSION, "other")):
        registry._by_conversation.setdefault(session, {})[(name, "s1")] = (
            make_test_terminal_instance(name, "s1", tmp_path)
        )
    seen: list[httpx.Request] = []
    runner_app = create_runner_app(
        terminal_registry=registry,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runner_app),
        base_url="http://runner",
        event_hooks={"request": [lambda request: _record(seen, request)]},
    )
    set_runner_router(_Router(client))  # type: ignore[arg-type]
    yield seen
    await client.aclose()


async def _record(seen: list[httpx.Request], request: httpx.Request) -> None:
    seen.append(request)


def _headers(name: str = "shot one.png", **extra: str) -> dict[str, str]:
    return {
        "Content-Type": "application/octet-stream",
        "X-Omnigent-Filename": quote(name, safe="-_.!~*'()"),
        **extra,
    }


async def _post(
    app: FastAPI,
    content: Any = b"png",
    *,
    headers: dict[str, str] | None = None,
    path: str = FILES,
) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        return await client.post(path, content=content, headers=headers or _headers())


async def _never_read() -> AsyncIterator[bytes]:
    raise AssertionError("the body was read")
    yield b""  # pragma: no cover


@pytest.mark.asyncio
async def test_stages_the_file_on_the_terminals_host_and_answers_its_path(
    runner: list[httpx.Request], data_dir: Path
) -> None:
    resp = await _post(_app())

    assert resp.status_code == 200, resp.text
    path = Path(resp.json()["path"])
    assert path.read_bytes() == b"png"
    assert path.name == "shot one.png"
    assert path.is_relative_to(data_dir / STAGING_DIRNAME / "bash-s1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Asked first whether the terminal takes files, then sent the bytes once.
    assert [(request.method, request.url.path) for request in runner] == [
        ("GET", FILES),
        ("POST", FILES),
    ]
    assert runner[1].headers["content-type"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_another_sessions_terminal_is_the_runners_404(runner: list[httpx.Request]) -> None:
    resp = await _post(
        _app(), path=f"/v1/sessions/{SESSION}/resources/terminals/terminal_other_s1/files"
    )

    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "not_found"
    assert [request.method for request in runner] == ["GET"]


# --- Every header refusal answers before a body byte is read ---


_HEADER_REFUSALS: list[tuple[str, dict[str, str | None], int, str | None]] = [
    ("no content type", {"Content-Type": None}, 415, None),
    ("text/plain", {"Content-Type": "text/plain"}, 415, None),
    ("form", {"Content-Type": "application/x-www-form-urlencoded"}, 415, None),
    ("multipart", {"Content-Type": "multipart/form-data; boundary=x"}, 415, None),
    ("JSON", {"Content-Type": "application/json"}, 415, None),
    ("untrusted origin", {"Origin": "https://evil.example"}, 403, None),
    ("an empty name", {"X-Omnigent-Filename": ""}, 400, "invalid_name"),
    ("a slash", {"X-Omnigent-Filename": "a%2Fb"}, 400, "invalid_name"),
    ("NUL", {"X-Omnigent-Filename": "a%00b"}, 400, "invalid_name"),
    ("invalid UTF-8", {"X-Omnigent-Filename": "a%FF"}, 400, "invalid_name"),
    ("a bidi control", {"X-Omnigent-Filename": "a%E2%80%AEb.png"}, 400, "invalid_name"),
    ("over-long", {"X-Omnigent-Filename": "a" * 300}, 400, "invalid_name"),
    ("a refused type", {"X-Omnigent-Filename": "tool.exe"}, 415, "unsupported_type"),
    ("agent headers", {"X-Omnigent-Orchestration-Source": "agent"}, 403, "agent_request"),
    ("an unknown terminal id", {}, 404, "not_found"),
]


@pytest.mark.asyncio
async def test_refuses_on_headers_with_the_body_unread(
    runner: list[httpx.Request], subtests: Any
) -> None:
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    app = _app()
    for label, case_headers, status, code in _HEADER_REFUSALS:
        with subtests.test(label=label):
            runner.clear()
            headers = dict(case_headers)
            if "X-Omnigent-Orchestration-Source" in headers:
                headers = {
                    ORCHESTRATION_SOURCE_HEADER: headers.pop("X-Omnigent-Orchestration-Source")
                }
            path = FILES if label != "an unknown terminal id" else FILES.replace(TERMINAL, "nope")
            sent = {**_headers(), "Content-Length": "3", **headers}
            resp = await _post(
                app,
                _never_read(),
                headers={key: value for key, value in sent.items() if value is not None},
                path=path,
            )

            assert resp.status_code == status, (label, resp.text)
            if code is not None:
                assert resp.json()["detail"]["code"] == code
            assert runner == []


@pytest.mark.asyncio
async def test_is_off_without_the_server_flag(runner: list[httpx.Request]) -> None:
    resp = await _post(
        _app(enabled=False), _never_read(), headers={**_headers(), "Content-Length": "3"}
    )

    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "feature_off"
    assert runner == []


@pytest.mark.asyncio
async def test_only_the_owner_may_send(runner: list[httpx.Request], subtests: Any) -> None:
    permissions = _StubPermissionStore()
    permissions.add_grant("editor@example.com", SESSION, LEVEL_EDIT)
    permissions.add_grant(OWNER, SESSION, LEVEL_OWNER)
    app = _app(permissions=permissions)

    for user, status in [
        ("stranger@example.com", 404),
        ("editor@example.com", 403),
        (OWNER, 200),
    ]:
        with subtests.test(user=user):
            runner.clear()
            resp = await _post(app, headers=_headers(**{"X-Forwarded-Email": user}))
            other = await _post(
                app,
                headers=_headers(**{"X-Forwarded-Email": user}),
                path=f"/v1/sessions/{OTHER_SESSION}/resources/terminals/terminal_other_s1/files",
            )

            assert resp.status_code == status, resp.text
            # The owner gets only a path, never anything typed; no grant on another session
            # reaches it.
            if status == 200:
                assert set(resp.json()) == {"path"}
            assert other.status_code in {403, 404}
            expected = [FILES, FILES] if status == 200 else []
            assert [request.url.path for request in runner] == expected


# --- Length and stream ---


@pytest.mark.asyncio
async def test_requires_a_length(runner: list[httpx.Request]) -> None:
    async def chunked() -> AsyncIterator[bytes]:
        yield b"png"

    resp = await _post(_app(), chunked())

    assert resp.status_code == 411
    assert runner == []


_TEN_MIB = 10 * 1024 * 1024


@pytest.mark.asyncio
async def test_takes_a_file_of_exactly_ten_mib_and_refuses_one_byte_more(
    runner: list[httpx.Request], data_dir: Path
) -> None:
    del data_dir
    # A PNG, whose composer cap is 50 MiB: the terminal's own 10 MiB cap is what refuses.
    at_cap = await _post(_app(), b"\x89PNG" + b"x" * (_TEN_MIB - 4))
    assert at_cap.status_code == 200, at_cap.text
    runner.clear()

    over = await _post(
        _app(), _never_read(), headers={**_headers(), "Content-Length": str(_TEN_MIB + 1)}
    )

    # Refused from the headers: nothing read, nothing sent to the runner.
    assert over.status_code == 413
    assert over.json()["detail"] == {
        "code": "too_large",
        "message": "Files over 10 MB can't be added to a terminal yet.",
    }
    assert runner == []


@pytest.mark.asyncio
async def test_a_type_the_composer_caps_lower_keeps_its_lower_cap(
    runner: list[httpx.Request],
) -> None:
    from omnigent.runtime.content_resolver import attachment_upload_limit

    svg_cap = attachment_upload_limit("image/svg+xml")
    # Under the terminal's own cap, so only the type's cap can refuse this one.
    assert svg_cap is not None and svg_cap + 1 < TERMINAL_FILE_MAX_BYTES

    resp = await _post(
        _app(),
        _never_read(),
        headers={**_headers("drawing.svg"), "Content-Length": str(svg_cap + 1)},
    )

    assert resp.status_code == 413
    assert runner == []


@pytest.mark.asyncio
async def test_a_body_that_isnt_its_declared_length_forwards_nothing(
    runner: list[httpx.Request], subtests: Any
) -> None:
    app = _app()
    for declared, sent, status in [(3, b"longer", 413), (10, b"short", 400)]:
        with subtests.test(declared=declared, sent=sent):
            runner.clear()

            async def body(sent: bytes = sent) -> AsyncIterator[bytes]:
                yield sent

            resp = await _post(
                app, body(), headers={**_headers(), "Content-Length": str(declared)}
            )

            assert resp.status_code == status
            assert [request.method for request in runner] == ["GET"]


@pytest.mark.asyncio
async def test_a_client_that_leaves_mid_body_forwards_nothing(
    runner: list[httpx.Request],
) -> None:
    app = _app()
    received: list[dict[str, Any]] = [
        {"type": "http.request", "body": b"pn", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": FILES,
        "raw_path": FILES.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (key.lower().encode(), value.encode())
            for key, value in {**_headers(), "Content-Length": "3", "Host": "server"}.items()
        ],
        "client": ("127.0.0.1", 1),
        "server": ("server", 80),
        "app": app,
    }

    async def receive() -> dict[str, Any]:
        return received.pop(0) if received else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)

    assert [request.method for request in runner] == ["GET"]


# --- In flight ---


def _busy(slots: UploadSlots, session_id: str, user_id: str | None) -> bool:
    try:
        with slots.hold(session_id, user_id):
            return False
    except HTTPException as exc:
        assert exc.status_code == 429
        assert exc.headers == {"Retry-After": "1"}
        return True


def test_one_file_per_session_and_per_user_and_a_few_per_process() -> None:
    slots = UploadSlots(2)
    with slots.hold("a", "alice"):
        assert _busy(slots, "a", "bob")
        # One person's other session can't take the second slot from everyone else.
        assert _busy(slots, "b", "alice")
        with slots.hold("b", "bob"):
            assert _busy(slots, "c", "carol")
    assert not _busy(slots, "a", "alice")


@pytest.mark.asyncio
async def test_a_stalled_body_times_out_and_frees_its_slot(
    runner: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal_file_upload, "MIN_READ_DEADLINE_S", 0.2)
    app = _app()

    async def stalled() -> AsyncIterator[bytes]:
        yield b"p"
        await asyncio.sleep(60)
        yield b"ng"

    resp = await asyncio.wait_for(
        _post(app, stalled(), headers={**_headers(), "Content-Length": "3"}), timeout=budget(10)
    )

    assert resp.status_code == 408
    assert resp.json()["detail"]["code"] == "incomplete"
    assert [request.method for request in runner] == ["GET"]
    # The slot is free again: the next file goes through.
    assert (await _post(app)).status_code == 200


def test_the_read_deadline_scales_with_the_size() -> None:
    from omnigent.server.terminal_file_upload import read_deadline_s, runner_stage_deadline_s

    assert read_deadline_s(10) == terminal_file_upload.MIN_READ_DEADLINE_S
    assert read_deadline_s(50 * 1024 * 1024) == pytest.approx(200, abs=1)
    # The runner gets the same rate for the base64 the tunnel carries.
    assert runner_stage_deadline_s(10) == terminal_file_upload.MIN_RUNNER_STAGE_DEADLINE_S
    assert runner_stage_deadline_s(50 * 1024 * 1024) == pytest.approx(267, abs=1)


@pytest.mark.asyncio
async def test_a_second_file_for_the_session_waits_its_turn(
    runner: list[httpx.Request],
) -> None:
    app = _app()
    release = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        await release.wait()
        yield b"png"

    first = asyncio.create_task(_post(app, slow(), headers={**_headers(), "Content-Length": "3"}))
    await poll_until_async(lambda: len(runner) == 1, timeout_s=budget(5))
    second = await _post(app, _never_read(), headers={**_headers(), "Content-Length": "3"})
    release.set()

    assert second.status_code == 429
    assert second.headers["retry-after"] == "1"
    assert (await first).status_code == 200


# --- Runners that can't take it ---


@pytest.mark.asyncio
async def test_a_runner_that_cant_take_files_is_refused_before_the_body(
    runner_globals_reset: None,  # noqa: F811
    data_dir: Path,
    subtests: Any,
) -> None:
    del runner_globals_reset, data_dir
    app = _app()
    for status, payload, code in [
        (404, {"detail": "Not Found"}, "runner_outdated"),
        (409, {"error": {"code": "sandbox_unsupported"}}, "sandbox_unsupported"),
        (409, {"error": {"code": "unsupported_platform"}}, "unsupported_platform"),
        (409, {"error": {"code": "something_new"}}, "failed"),
    ]:
        with subtests.test(code=code):

            def answer(
                request: httpx.Request, status: int = status, payload: Any = payload
            ) -> httpx.Response:
                assert request.method == "GET"
                return httpx.Response(status, json=payload)

            transport = httpx.MockTransport(answer)
            async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
                set_runner_router(_Router(client))  # type: ignore[arg-type]
                resp = await _post(
                    app, _never_read(), headers={**_headers(), "Content-Length": "3"}
                )

            assert resp.json()["detail"]["code"] == code
            assert resp.status_code == (502 if code == "failed" else status)


@pytest.mark.asyncio
async def test_a_data_dir_staging_would_refuse_is_refused_at_the_probe(
    runner: list[httpx.Request], data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = data_dir.parent / "linked-data"
    link.symlink_to(data_dir)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(link))

    resp = await _post(_app(), _never_read(), headers={**_headers(), "Content-Length": "3"})

    # Refused before the body, as the write would be; nothing is staged.
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "unsafe_anchor"
    # It says what to fix, without naming any path.
    assert "writable only by you" in resp.json()["detail"]["message"]
    assert [request.method for request in runner] == ["GET"]
    assert not (data_dir / STAGING_DIRNAME).exists()


# --- One frame on the real tunnel ---


class _TunnelSocket:
    """A runner end of the tunnel that answers the probe and the file, keeping frame sizes."""

    def __init__(self) -> None:
        self.frames: list[int] = []

    async def send_text(self, data: str) -> None:
        raise AssertionError("frames go through the outbound queue")

    async def receive_text(self) -> str:
        return await asyncio.Future()


async def _answer_frames(registry: Any, socket: _TunnelSocket) -> None:
    """Drain the server's outbound frames as the runner would, answering each request."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        ResponseBodyFrame,
        ResponseEndFrame,
        ResponseHeadFrame,
    )

    session = registry.get("runner_one")
    while True:
        outbound = await session.outbound_queue.get()
        # Base64 and JSON are ASCII, so the length is the frame's size. Only the head is
        # parsed, so the measurement below sees the server's copies, not this fake's.
        socket.frames.append(len(outbound.data))
        head = outbound.data[:4096]
        del outbound
        method = re.search(r'"method":\s*"([A-Z]+)"', head)
        request_id = re.search(r'"id":\s*"([0-9a-f]+)"', head)
        if method is None or request_id is None:
            continue
        payload = (
            {"max_bytes": TERMINAL_FILE_MAX_BYTES}
            if method.group(1) == "GET"
            else {"path": "/staged/shot.png"}
        )
        request_id = request_id.group(1)
        registry.route_response_frame(
            "runner_one",
            ResponseHeadFrame(
                id=request_id, status=200, headers=[["content-type", "application/json"]]
            ),
        )
        registry.route_response_frame(
            "runner_one",
            ResponseBodyFrame(id=request_id, body=json.dumps(payload), encoding="utf-8"),
        )
        registry.route_response_frame("runner_one", ResponseEndFrame(id=request_id))


@pytest.fixture
async def tunnel(
    runner_globals_reset: None,  # noqa: F811
    data_dir: Path,
) -> AsyncIterator[_TunnelSocket]:
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport

    del runner_globals_reset, data_dir
    socket = _TunnelSocket()
    registry = TunnelRegistry()
    hello = HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])
    registry.register("runner_one", socket, hello)
    pump = asyncio.create_task(_answer_frames(registry, socket))
    client = httpx.AsyncClient(
        transport=WSTunnelTransport(registry, "runner_one"),
        base_url="http://runner",
        timeout=httpx.Timeout(30.0),
    )
    set_runner_router(_Router(client))  # type: ignore[arg-type]
    yield socket
    pump.cancel()
    await client.aclose()


@pytest.mark.asyncio
async def test_a_file_at_the_cap_crosses_the_real_tunnel_framing_in_about_six_copies(
    tunnel: _TunnelSocket,
) -> None:
    content = b"\x89PNG" + b"x" * (TERMINAL_FILE_MAX_BYTES - 4)

    async def body() -> AsyncIterator[bytes]:
        for start in range(0, len(content), 1 << 20):
            yield content[start : start + (1 << 20)]

    # App construction compiles code that can resize coverage's cache inside the measured window.
    app = _app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        request = client.build_request(
            "POST",
            FILES,
            content=body(),
            headers={**_headers(), "Content-Length": str(len(content))},
        )
        tracemalloc.start()
        try:
            baseline, _ = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            resp = await client.send(request)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"path": "/staged/shot.png"}
    probe, sent = tunnel.frames
    assert probe < 64 * 1024
    assert sent < RUNNER_TUNNEL_MAX_MESSAGE_BYTES
    assert sent - math.ceil(len(content) / 3) * 4 < 64 * 1024
    # About six copies at the peak: the body and its bytes, then the base64, the frame JSON
    # and its escaped copy, a third larger each. About 61 MB at the cap.
    assert peak - baseline < 7 * len(content), peak - baseline


class _UnroutableRouter:
    """A router whose session lives on another replica's tunnel."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def client_for_session_resources(self, session_id: str, **_: object) -> _RoutedRunner:
        raise self.error

    client_for_session_control = client_for_session_resources


@pytest.mark.asyncio
async def test_keeps_the_wrong_replica_signal_for_the_client_to_resend(
    runner_globals_reset: None,  # noqa: F811
    data_dir: Path,
) -> None:
    from fastapi import Request
    from fastapi.responses import JSONResponse

    from omnigent.errors import WrongReplicaError

    del runner_globals_reset, data_dir
    wrong_replica = WrongReplicaError("host is on another replica", host_id=uuid.uuid4().hex)
    reached: list[WrongReplicaError] = []
    app = _app()

    async def handle(request: Request, exc: Exception) -> JSONResponse:
        del request
        assert isinstance(exc, WrongReplicaError)
        reached.append(exc)
        return JSONResponse(status_code=exc.http_status, content={"host_id": exc.host_id})

    app.add_exception_handler(WrongReplicaError, handle)
    set_runner_router(_UnroutableRouter(wrong_replica))  # type: ignore[arg-type]

    resp = await _post(app, _never_read(), headers={**_headers(), "Content-Length": "3"})

    # The very error, with its host, reaches the handler that tells the client where to resend.
    assert reached == [wrong_replica]
    assert resp.status_code == wrong_replica.http_status != 503
    assert resp.json() == {"host_id": wrong_replica.host_id}


class _ControlOnlyRouter(_Router):
    """Resource routing fails, as saved-agent admission can for an older runner; control works."""

    def client_for_session_resources(self, session_id: str, **_: object) -> _RoutedRunner:
        from omnigent.errors import OmnigentError

        raise OmnigentError("the session's agent bundle couldn't be loaded")

    def client_for_session_control(self, session_id: str, **_: object) -> _RoutedRunner:
        return _RoutedRunner(self.client)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_reaches_the_terminals_runner_by_control_routing(
    runner: list[httpx.Request], data_dir: Path
) -> None:
    from omnigent.runtime import get_runner_router

    del data_dir
    routed = get_runner_router()
    assert isinstance(routed, _Router)
    set_runner_router(_ControlOnlyRouter(routed.client))  # type: ignore[arg-type]

    resp = await _post(_app())

    # Like the other terminal routes, so the runner itself answers, not agent admission.
    assert resp.status_code == 200, resp.text
    assert [request.method for request in runner] == ["GET", "POST"]


@pytest.mark.asyncio
async def test_says_a_quota_refusal_the_runner_answers_after_its_probe(
    runner: list[httpx.Request], data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del data_dir
    monkeypatch.setattr(
        file_staging, "_process_staging", file_staging.TerminalFileStaging(terminal_quota=1)
    )

    resp = await _post(_app())

    assert [request.method for request in runner] == ["GET", "POST"]
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "terminal_quota",
        "message": "This terminal holds too many added files. Close it to remove them.",
    }


@pytest.mark.asyncio
async def test_refuses_a_path_the_runner_answers_badly(
    runner_globals_reset: None,  # noqa: F811
    data_dir: Path,
    subtests: Any,
) -> None:
    del runner_globals_reset, data_dir
    app = _app()
    answers: dict[str, object] = {
        "relative": {"path": "relative/shot.png"},
        "not a string": {"path": 7},
        "missing": {},
        "not json": "not json",
    }
    for label, answer in answers.items():
        with subtests.test(answer=label):

            def respond(request: httpx.Request, answer: object = answer) -> httpx.Response:
                if request.method == "GET":
                    return httpx.Response(200, json={"max_bytes": TERMINAL_FILE_MAX_BYTES})
                if isinstance(answer, str):
                    return httpx.Response(200, text=answer)
                return httpx.Response(200, json=answer)

            transport = httpx.MockTransport(respond)
            async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
                set_runner_router(_Router(client))  # type: ignore[arg-type]
                resp = await _post(app)

            assert resp.status_code == 502
            assert resp.json()["detail"]["code"] == "failed"


class _SilentRunner(httpx.AsyncBaseTransport):
    """A runner that never answers *stalls* requests and, as the tunnel does, ignores timeouts."""

    def __init__(self, stalls: str) -> None:
        self.stalls = stalls
        self.waiting = asyncio.Event()
        self.abandonable: list[bool] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from omnigent.runner.transports.ws_tunnel.transport import CANCEL_ON_ABANDON

        self.abandonable.append(request.extensions.get(CANCEL_ON_ABANDON) is True)
        if request.method == self.stalls:
            self.waiting.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={"max_bytes": TERMINAL_FILE_MAX_BYTES, "path": "/s/a.png"})


@pytest.mark.asyncio
async def test_a_runner_that_never_answers_is_refused_in_time_and_frees_the_slot(
    runner_globals_reset: None,  # noqa: F811
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    subtests: Any,
) -> None:
    del runner_globals_reset, data_dir
    monkeypatch.setattr(terminal_file_upload, "RUNNER_PROBE_DEADLINE_S", 0.2)
    monkeypatch.setattr(terminal_file_upload, "MIN_RUNNER_STAGE_DEADLINE_S", 0.2)
    app = _app()
    for stalls, status, code in [
        ("GET", 503, "runner_unavailable"),
        ("POST", 504, "runner_timeout"),
    ]:
        with subtests.test(stalls=stalls):
            silent = _SilentRunner(stalls)
            async with httpx.AsyncClient(transport=silent, base_url="http://runner") as client:
                set_runner_router(_Router(client))  # type: ignore[arg-type]
                resp = await asyncio.wait_for(_post(app), timeout=budget(10))
                assert silent.waiting.is_set()
                assert resp.status_code == status
                assert resp.json()["detail"]["code"] == code
                # The slot is free again: the session's next file is taken, not told to wait.
                silent.stalls = "nothing"
                assert (await _post(app)).status_code == 200
                # Each runner call asks the tunnel to drop it, not deliver it late, once given up.
                assert silent.abandonable and all(silent.abandonable)
