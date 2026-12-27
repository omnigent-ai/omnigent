"""The opencode-native runner releases its port before ``opencode serve`` binds it, so
no request carrying the session password may go out until the spawned process tree holds the
listening socket."""

import asyncio
import contextlib
import functools
import os
import signal
import socket
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.opencode_native import app_server
from omnigent.harnesses.opencode_native.app_server import OpenCodeNativeServer, client_for_state
from omnigent.harnesses.opencode_native.bridge import (
    OpenCodeNativeBridgeState,
    clear_bridge_state,
    read_bridge_state,
    update_active_message_id,
    update_opencode_session_id,
    update_root_session_ids,
    write_bridge_state,
)
from omnigent.harnesses.opencode_native.client import (
    OpenCodeClient,
    OpenCodeEvent,
    OpenCodeListenerOwnershipError,
)
from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
from omnigent.harnesses.opencode_native.http_transport import OpenCodeHttpTransport

_HOST = "127.0.0.1"


def _listen() -> socket.socket:
    listener = socket.socket()
    listener.bind((_HOST, 0))
    listener.listen()
    return listener


def _child(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)


def test_lookup_finds_the_childs_own_listener() -> None:
    child = _child(
        "import socket,sys,time\n"
        "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
        "print(s.getsockname()[1],flush=True);time.sleep(30)\n"
    )
    try:
        port = int(child.stdout.readline())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
        assert not app_server._process_tree_listens_on(child.pid, hostname="0.0.0.0", port=port)
    finally:
        child.kill()
        child.wait()


def test_lookup_rejects_a_listener_someone_else_holds() -> None:
    foreign = _listen()
    child = _child("import time;time.sleep(30)")
    try:
        port = foreign.getsockname()[1]
        assert not app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        child.kill()
        child.wait()
        foreign.close()


def test_lookup_fails_closed_for_a_process_that_is_gone() -> None:
    child = _child("pass")
    child.wait()
    assert not app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=1)


def _server_with(process: subprocess.Popen[bytes], port: int) -> OpenCodeNativeServer:
    server = OpenCodeNativeServer.__new__(OpenCodeNativeServer)
    server.hostname = _HOST
    server.port = port
    server.process = process
    server.auth_secret = "session-password"
    server.version = None
    server.recent_stderr = deque()
    server._stderr_reader = None
    return server


def test_readiness_probe_never_reaches_a_foreign_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = _listen()
    accepted: list[socket.socket] = []
    foreign.settimeout(0.05)
    stop = threading.Event()

    def accept_all() -> None:
        while not stop.is_set():
            try:
                connection, _ = foreign.accept()
            except OSError:
                continue
            accepted.append(connection)

    thread = threading.Thread(target=accept_all, daemon=True)
    thread.start()
    child = _child("import time;time.sleep(30)")
    monkeypatch.setattr(OpenCodeNativeServer, "_stderr_excerpt", lambda self: "")
    try:
        server = _server_with(child, foreign.getsockname()[1])
        with pytest.raises(RuntimeError, match="did not become ready"):
            asyncio.run(server._wait_until_ready(attempts=3, delay=0.01))
    finally:
        stop.set()
        thread.join()
        child.kill()
        child.wait()
        for connection in accepted:
            connection.close()
        foreign.close()
    assert accepted == [], "the runner connected to a listener its child does not own"


_HTTP_CHILD = """
import http.server, json, socket, sys
status = int(sys.argv[1])
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"version": "9.9.9"}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.serve_forever()
"""


_LISTENER_CODE = (
    "import socket,time\n"
    "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
    "print(s.getsockname()[1],flush=True);time.sleep(30)\n"
)


def test_lookup_walks_to_a_grandchild_listener() -> None:
    # The walk follows each parent's children list, so a listener two levels down is found.
    child = _child(
        "import subprocess,sys,time\n"
        f"g=subprocess.Popen([sys.executable,'-c',{_LISTENER_CODE!r}],stdout=subprocess.PIPE)\n"
        "print(g.stdout.readline().decode().strip(), g.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    grandchild_pid = None
    try:
        port, grandchild_pid = map(int, child.stdout.readline().split())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        if grandchild_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)
        child.kill()
        child.wait()


@pytest.mark.parametrize("status", [200, 401])
def test_readiness_probe_reaches_the_childs_own_server(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", _HTTP_CHILD, str(status)], stdout=subprocess.PIPE
    )
    monkeypatch.setattr(OpenCodeNativeServer, "_stderr_excerpt", lambda self: "")
    try:
        server = _server_with(child, int(child.stdout.readline()))
        if status == 200:
            asyncio.run(server._wait_until_ready(attempts=50, delay=0.05))
            assert server.version == "9.9.9"
        else:
            with pytest.raises(RuntimeError, match="rejected the per-session password"):
                asyncio.run(server._wait_until_ready(attempts=50, delay=0.05))
    finally:
        child.kill()
        child.wait()


def test_lookup_falls_back_to_psutil_without_proc_children_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A kernel without CONFIG_PROC_CHILDREN has /proc but no task/<tid>/children files.
    if not os.path.isdir("/proc"):
        pytest.skip("needs /proc")
    real_read_text = app_server.Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "children":
            raise FileNotFoundError(str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(app_server.Path, "read_text", read_text)
    child = _child(
        "import subprocess,sys,time\n"
        f"g=subprocess.Popen([sys.executable,'-c',{_LISTENER_CODE!r}],stdout=subprocess.PIPE)\n"
        "print(g.stdout.readline().decode().strip(), g.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    grandchild_pid = None
    try:
        port, grandchild_pid = map(int, child.stdout.readline().split())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        if grandchild_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)
        child.kill()
        child.wait()


def test_an_uninspectable_tree_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    class _Denied:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def net_connections(self, kind: str):
            raise app_server.psutil.AccessDenied(self.pid)

        def connections(self, kind: str):
            raise app_server.psutil.AccessDenied(self.pid)

    monkeypatch.setattr(app_server, "_descendant_pids", lambda pid: [pid])
    monkeypatch.setattr(app_server.psutil, "Process", _Denied)
    app_server._UNINSPECTABLE_WARNED.discard(424242)
    with caplog.at_level(logging.WARNING, logger=app_server.__name__):
        for _ in range(3):
            assert not app_server._process_tree_listens_on(424242, hostname="127.0.0.1", port=1234)
    warnings = [
        r
        for r in caplog.records
        if "Can't inspect the opencode serve process tree" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "pid=424242" in warnings[0].getMessage() and "port=1234" in warnings[0].getMessage()


def _accept_loop(
    listener: socket.socket,
) -> tuple[list[socket.socket], threading.Event, threading.Thread]:
    accepted: list[socket.socket] = []
    listener.settimeout(0.05)
    stop = threading.Event()

    def _run() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                continue
            accepted.append(conn)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return accepted, stop, thread


def test_server_client_refuses_foreign_listener_after_child_exits() -> None:
    foreign = _listen()
    accepted, stop, thread = _accept_loop(foreign)
    child = _child("pass")
    child.wait()
    try:
        server = _server_with(child, foreign.getsockname()[1])
        server.workspace = Path("/tmp")

        async def _exercise() -> None:
            client = server.client()
            try:
                with pytest.raises(OpenCodeListenerOwnershipError):
                    await client.info()
            finally:
                await client.aclose()

        asyncio.run(_exercise())
    finally:
        stop.set()
        thread.join()
        for conn in accepted:
            conn.close()
        foreign.close()
    assert accepted == [], "server.client() connected to a foreign listener on the freed port"


def test_forwarder_stops_without_connecting_to_foreign_listener_after_child_exits(
    tmp_path: Path,
) -> None:
    foreign = _listen()
    accepted, stop, thread = _accept_loop(foreign)
    child = _child("pass")
    child.wait()
    try:
        server = _server_with(child, foreign.getsockname()[1])
        server.workspace = tmp_path

        async def _exercise() -> None:
            client = server.client()
            forwarder = OpenCodeNativeForwarder(
                session_id="conv_test",
                opencode_session_id="ses_test",
                opencode_client=client,
                server_client=object(),  # type: ignore[arg-type]
                bridge_dir=tmp_path,
                workspace=str(tmp_path),
            )
            try:
                await asyncio.wait_for(forwarder.run(max_reconnects=3), timeout=5.0)
            finally:
                await client.aclose()

        asyncio.run(_exercise())
    finally:
        stop.set()
        thread.join()
        for conn in accepted:
            conn.close()
        foreign.close()
    assert accepted == [], "forwarder reconnected to a foreign listener after the child exited"


def test_bridge_state_clients_refuse_foreign_listener_after_child_exits(tmp_path: Path) -> None:
    foreign = _listen()
    accepted, stop, thread = _accept_loop(foreign)
    child = _child("pass")
    child.wait()
    port = foreign.getsockname()[1]
    base_url = f"http://{_HOST}:{port}"
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_test",
            server_base_url=base_url,
            opencode_session_id="ses_test",
            auth_secret="session-password",
            workspace=str(tmp_path),
            server_pid=child.pid,
        ),
    )
    loaded = read_bridge_state(tmp_path)
    assert loaded is not None and loaded.server_pid == child.pid
    try:

        async def _exercise() -> None:
            direct = client_for_state(
                base_url=loaded.server_base_url,
                auth_secret=loaded.auth_secret,
                directory=loaded.workspace,
                server_pid=loaded.server_pid,
            )
            try:
                with pytest.raises(OpenCodeListenerOwnershipError):
                    await direct.interrupt(loaded.opencode_session_id)
                with pytest.raises(OpenCodeListenerOwnershipError):
                    await direct.list_models()
            finally:
                await direct.aclose()

            transport = OpenCodeHttpTransport(bridge_dir=tmp_path, directory=str(tmp_path))
            tclient = transport._client()
            try:
                with pytest.raises(OpenCodeListenerOwnershipError):
                    await tclient.info()
            finally:
                await tclient.aclose()

        asyncio.run(_exercise())
    finally:
        stop.set()
        thread.join()
        for conn in accepted:
            conn.close()
        foreign.close()
    assert accepted == [], "bridge-state client connected to a foreign listener on the freed port"


def test_server_and_bridge_clients_succeed_against_owned_child_http_server(
    tmp_path: Path,
) -> None:
    child = subprocess.Popen([sys.executable, "-c", _HTTP_CHILD, "200"], stdout=subprocess.PIPE)
    try:
        port = int(child.stdout.readline())
        server = _server_with(child, port)
        server.workspace = tmp_path

        async def _exercise() -> None:
            s_client = server.client()
            try:
                info = await s_client.info()
                assert info["version"] == "9.9.9"
            finally:
                await s_client.aclose()

            b_client = client_for_state(
                base_url=f"http://{_HOST}:{port}",
                auth_secret="session-password",
                directory=str(tmp_path),
                server_pid=child.pid,
            )
            try:
                info = await b_client.info()
                assert info["version"] == "9.9.9"
            finally:
                await b_client.aclose()

        asyncio.run(_exercise())
    finally:
        child.kill()
        child.wait()


def test_lookup_rejects_mismatched_start_id_for_pid_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _child(
        "import socket,sys,time\n"
        "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
        "print(s.getsockname()[1],flush=True);time.sleep(30)\n"
    )
    try:
        port = int(child.stdout.readline())
        real_start_id = app_server._process_start_id(child.pid)
        assert real_start_id is not None
        assert app_server._process_tree_listens_on(
            child.pid, hostname=_HOST, port=port, expected_start_id=real_start_id
        )
        assert not app_server._process_tree_listens_on(
            child.pid, hostname=_HOST, port=port, expected_start_id=f"{real_start_id}-stale"
        )
        # Off Linux, a generation created half a second earlier is a different process.
        real_isdir = os.path.isdir
        monkeypatch.setattr(os.path, "isdir", lambda path: path != "/proc" and real_isdir(path))
        monkeypatch.setattr(app_server, "process_create_time", lambda pid: 1000.5)
        listens = functools.partial(
            app_server._process_tree_listens_on, child.pid, hostname=_HOST, port=port
        )
        assert listens(expected_start_id=app_server._process_start_id(child.pid))
        assert not listens(expected_start_id=f"psutil:{1000.0!r}")
    finally:
        child.kill()
        child.wait()


def test_forwarder_reply_ownership_loss_cancels_open_stream_and_finalizes_active_turn(
    tmp_path: Path,
) -> None:
    posted: list[tuple[str, dict[str, object]]] = []

    class _FakeServerClient:
        async def post(
            self, path: str, *, json: dict[str, object], timeout: float = 10.0
        ) -> object:
            posted.append((path, json))
            return object()

    class _FakeOpenCode:
        async def stream_events(self):
            yield OpenCodeEvent(
                id="evt_1",
                type="session.execution.started",
                data={"sessionID": "ses_test"},
                location=None,
            )
            yield OpenCodeEvent(
                id="evt_2",
                type="permission.asked",
                data={
                    "sessionID": "ses_test",
                    "id": "per_1",
                    "permission": "bash",
                    "patterns": ["ls"],
                },
                location=None,
            )
            # Keep stream open until cancelled by ownership-loss teardown.
            await asyncio.Event().wait()

        async def list_messages(self, session_id: str, **kwargs):
            return []

        async def list_permissions(self, session_id: str):
            return []

        async def list_forms(self, session_id: str):
            return []

        async def reply_permission(self, session_id: str, request_id: str, decision: str):
            raise OpenCodeListenerOwnershipError("lost listener ownership")

    async def _exercise() -> None:
        forwarder = OpenCodeNativeForwarder(
            session_id="conv_test",
            opencode_session_id="ses_test",
            opencode_client=_FakeOpenCode(),  # type: ignore[arg-type]
            server_client=_FakeServerClient(),  # type: ignore[arg-type]
            bridge_dir=tmp_path,
            workspace=str(tmp_path),
        )
        await asyncio.wait_for(forwarder.run(max_reconnects=3), timeout=5.0)
        assert forwarder._ownership_lost.is_set()
        assert not forwarder._turns["ses_test"].turn_active

    asyncio.run(_exercise())
    statuses = [
        payload["data"].get("status")
        for _, payload in posted
        if payload.get("type") == "external_session_status"
        and isinstance(payload.get("data"), dict)
    ]
    assert statuses == ["failed"], f"expected terminal failed status, got {statuses!r}"


def test_update_after_clear_bridge_state_does_not_recreate_state(tmp_path: Path) -> None:
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_test",
            server_base_url="http://127.0.0.1:41234",
            opencode_session_id="ses_test",
            auth_secret="secret",
            server_pid=12345,
            server_start_id="linux:boot1:100",
        ),
    )
    loaded = read_bridge_state(tmp_path)
    assert loaded is not None and loaded.server_start_id == "linux:boot1:100"
    clear_bridge_state(tmp_path)
    assert read_bridge_state(tmp_path) is None
    update_active_message_id(tmp_path, "msg_1", status="busy")
    update_opencode_session_id(tmp_path, "ses_new", root_session_ids=["ses_new", "ses_test"])
    update_root_session_ids(tmp_path, ["ses_new", "ses_test"])
    assert read_bridge_state(tmp_path) is None


def test_forwarder_priming_ownership_loss_stops_stream(tmp_path: Path) -> None:
    class _FakeOpenCode:
        async def stream_events(self):
            yield OpenCodeEvent(
                id="evt_0",
                type="server.connected",
                data={},
                location=None,
            )
            await asyncio.Event().wait()

        async def list_messages(self, session_id: str, **kwargs):
            raise OpenCodeListenerOwnershipError("lost listener ownership during seed")

    async def _exercise() -> None:
        forwarder = OpenCodeNativeForwarder(
            session_id="conv_test",
            opencode_session_id="ses_test",
            opencode_client=_FakeOpenCode(),  # type: ignore[arg-type]
            server_client=object(),  # type: ignore[arg-type]
            bridge_dir=tmp_path,
            workspace=str(tmp_path),
        )
        await asyncio.wait_for(forwarder.run(max_reconnects=3), timeout=5.0)
        assert forwarder._ownership_lost.is_set()

    asyncio.run(_exercise())


def test_transient_listener_inspection_blip_retries_without_killing_session() -> None:
    calls = 0

    def _flaky_verifier() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    async def _exercise() -> None:
        client = OpenCodeClient("http://127.0.0.1:1", verify_listener=_flaky_verifier)
        try:
            await client._ensure_listener_owned()
        finally:
            await client.aclose()

    asyncio.run(_exercise())
    assert calls == 2


@pytest.mark.parametrize(
    ("root_sessions", "first_root_end"),
    [
        (["ses_test"], None),
        (["ses_test", "ses_new"], None),
        (["ses_test", "ses_new"], "failed"),
        (["ses_test", "ses_new"], "shutdown"),
    ],
    ids=["one-root", "two-roots", "two-roots-first-failed", "two-roots-first-cut-short"],
)
def test_ownership_loss_posts_failed_status_even_if_flush_raises(
    tmp_path: Path, root_sessions: list[str], first_root_end: str | None
) -> None:
    """Active root turns, including a TUI-created root's, end with one failed edge.

    It keeps the error and cut-short marker of a root that ended while another ran.
    """
    posted: list[dict[str, object]] = []
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_test",
            server_base_url="http://127.0.0.1:41234",
            opencode_session_id="ses_test",
            active_message_id="msg_1",
            status="busy",
        ),
    )

    class _FakeServerClient:
        async def post(
            self, path: str, *, json: dict[str, object], timeout: float = 10.0
        ) -> object:
            posted.append(json)
            if json.get("type") == "external_conversation_item":
                raise RuntimeError("item persistence failed")
            return object()

    def _event(event_type: str, session_id: str, **data: object) -> OpenCodeEvent:
        return OpenCodeEvent(
            id=None, type=event_type, data={"sessionID": session_id, **data}, location=None
        )

    class _FakeOpenCode:
        async def stream_events(self):
            for session_id in root_sessions[1:]:
                yield _event("session.created", session_id)
            for session_id in root_sessions:
                message_id = f"msg_{session_id}"
                yield _event("session.execution.started", session_id)
                yield _event("session.step.started", session_id, assistantMessageID=message_id)
                yield _event(
                    "session.text.ended",
                    session_id,
                    assistantMessageID=message_id,
                    ordinal=0,
                    text=f"reply in {session_id}",
                )
            if first_root_end == "failed":
                error = {"type": "provider.api", "message": "rate limited"}
                yield _event("session.execution.failed", "ses_test", error=error)
            elif first_root_end == "shutdown":
                yield _event("session.execution.interrupted", "ses_test", reason="shutdown")
            raise OpenCodeListenerOwnershipError("lost listener")

        async def list_messages(self, session_id: str, **kwargs):
            return []

        async def list_permissions(self, session_id: str):
            return []

        async def list_forms(self, session_id: str):
            return []

    async def _exercise() -> None:
        forwarder = OpenCodeNativeForwarder(
            session_id="conv_test",
            opencode_session_id="ses_test",
            opencode_client=_FakeOpenCode(),  # type: ignore[arg-type]
            server_client=_FakeServerClient(),  # type: ignore[arg-type]
            bridge_dir=tmp_path,
            workspace=str(tmp_path),
        )
        await asyncio.wait_for(forwarder.run(max_reconnects=3), timeout=5.0)
        assert not any(forwarder._turns[session_id].turn_active for session_id in root_sessions)

    asyncio.run(_exercise())

    def _posted(event_type: str) -> list[Any]:
        return [payload["data"] for payload in posted if payload["type"] == event_type]

    assert [
        item["item_data"]["content"][0]["text"] for item in _posted("external_conversation_item")
    ] == [f"reply in {session_id}" for session_id in root_sessions]
    running = {"status": "running", "response_id": "msg_ses_test"}
    expected: list[tuple[str, dict[str, object]]] = [("external_session_status", running)] * len(
        root_sessions
    )
    if first_root_end == "shutdown":
        expected.append(("external_session_interrupted", {"response_id": "msg_ses_test"}))
    error: dict[str, object] = (
        {"output": "rate limited"}
        if first_root_end == "failed"
        else {"error": "OpenCode server exited or lost listener ownership"}
    )
    failed = {"status": "failed", "response_id": "msg_ses_test", **error}
    expected.append(("external_session_status", failed))
    assert [
        (payload["type"], payload["data"])
        for payload in posted
        if payload["type"] in ("external_session_status", "external_session_interrupted")
    ] == expected
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert (state.active_message_id, state.status) == (None, "idle")


def test_linux_start_id_parses_non_utf8_comm_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    real_read_bytes = app_server.Path.read_bytes
    fake_stat = (
        b"4242 (\xff\xfe)bad) S "
        + b" ".join(str(i).encode("ascii") for i in range(18))
        + b" 987654 0\n"
    )

    def _read_bytes(self: Path) -> bytes:
        if str(self) == "/proc/sys/kernel/random/boot_id":
            return b"boot-uuid-1\n"
        if str(self) == "/proc/4242/stat":
            return fake_stat
        return real_read_bytes(self)

    monkeypatch.setattr(app_server.Path, "read_bytes", _read_bytes)
    assert app_server._linux_process_start_id(4242) == "linux:boot-uuid-1:987654"
