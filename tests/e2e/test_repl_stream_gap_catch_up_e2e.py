"""A reply saved while the REPL's session stream is reconnecting is shown once after the reopen.

The fault proxy follows each request on a keep-alive connection, so it can cut
the connection carrying the live stream and answer stream reopens with 502
while every other request passes through.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.terminal_screen import TerminalScreen
from tests.e2e.conftest import configure_mock_llm, find_free_port, reset_mock_llm

pexpect = pytest.importorskip("pexpect")

_REPO_ROOT = Path(__file__).resolve().parents[2]
# How long after sending a held reply's stream is cut; the reply is held 6 s.
_CUT_AFTER_S = 2.0
_BAD_GATEWAY = (
    b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
    b"Content-Length: 11\r\nConnection: close\r\n\r\nBad Gateway"
)
_STREAM_REQUEST = re.compile(rb"^GET /v1/sessions/[^/ ?]+/stream[ ?]")
_ITEMS_REQUEST = re.compile(rb"^GET /v1/sessions/[^/ ?]+/items[ ?]")
_CONTENT_LENGTH = re.compile(rb"\r\ncontent-length:\s*(\d+)", re.IGNORECASE)
_CHUNKED = re.compile(rb"\r\ntransfer-encoding:[^\r]*chunked", re.IGNORECASE)


class _StreamFaultProxy:
    """TCP proxy that can cut the session stream and fail its reopens with 502.

    Parses request heads on each client connection (HTTP/1.1, no pipelining),
    so it knows which connection currently carries a stream request even when
    the client reuses a keep-alive connection for it.
    """

    def __init__(self, upstream_port: int, listen_port: int) -> None:
        self.upstream_port = upstream_port
        self.listen_port = listen_port
        self.cuts = 0
        self.rejected_opens = 0
        self.stream_opens = 0
        self._failing = False
        self.held_reads = 0
        self._holding_reads = False
        self._live_streams: set[asyncio.StreamWriter] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def cut_streams_and_fail_reopens(self) -> None:
        """Cut every live stream connection; answer stream opens with 502 until lifted."""
        assert self._loop is not None
        done = threading.Event()

        def _apply() -> None:
            self._failing = True
            for writer in list(self._live_streams):
                self.cuts += 1
                writer.transport.abort()
            self._live_streams.clear()
            done.set()

        self._loop.call_soon_threadsafe(_apply)
        assert done.wait(timeout=10), "proxy loop did not apply the fault"

    def hold_item_reads(self) -> None:
        """Hold the REPL's item-list requests until :meth:`release_item_reads`."""
        self._holding_reads = True

    def release_item_reads(self) -> None:
        """Forward held item-list requests."""
        self._holding_reads = False

    def allow_reopens(self) -> None:
        """Let stream opens through again."""
        self._failing = False

    async def _handle(self, creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter) -> None:
        try:
            ureader, uwriter = await asyncio.open_connection("127.0.0.1", self.upstream_port)
        except OSError:
            cwriter.close()
            return

        async def pump_c2s() -> None:
            buf = b""
            body_left = 0
            inspecting = True
            try:
                while True:
                    data = await creader.read(65536)
                    if not data:
                        break
                    if not inspecting:
                        uwriter.write(data)
                        await uwriter.drain()
                        continue
                    buf += data
                    out = b""
                    while buf:
                        if body_left:
                            take = min(body_left, len(buf))
                            out += buf[:take]
                            buf = buf[take:]
                            body_left -= take
                            continue
                        end = buf.find(b"\r\n\r\n")
                        if end < 0:
                            break
                        head = buf[: end + 4]
                        buf = buf[end + 4 :]
                        if _ITEMS_REQUEST.match(head) and self._holding_reads:
                            self.held_reads += 1
                            while self._holding_reads:
                                await asyncio.sleep(0.05)
                        if _STREAM_REQUEST.match(head):
                            if self._failing:
                                self.rejected_opens += 1
                                cwriter.write(_BAD_GATEWAY)
                                with contextlib.suppress(ConnectionError, OSError):
                                    await cwriter.drain()
                                cwriter.close()
                                uwriter.transport.abort()
                                return
                            self.stream_opens += 1
                            self._live_streams.add(cwriter)
                        else:
                            self._live_streams.discard(cwriter)
                        out += head
                        if _CHUNKED.search(head):
                            # Not sent by the REPL; stop parsing, keep forwarding.
                            inspecting = False
                            out += buf
                            buf = b""
                            break
                        match = _CONTENT_LENGTH.search(head)
                        body_left = int(match.group(1)) if match else 0
                    if out:
                        uwriter.write(out)
                        await uwriter.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                self._live_streams.discard(cwriter)
                with contextlib.suppress(OSError):
                    uwriter.write_eof()

        async def pump_s2c() -> None:
            try:
                while True:
                    data = await ureader.read(65536)
                    if not data:
                        break
                    cwriter.write(data)
                    await cwriter.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                self._live_streams.discard(cwriter)
                with contextlib.suppress(OSError):
                    cwriter.close()

        await asyncio.gather(pump_c2s(), pump_s2c(), return_exceptions=True)
        uwriter.close()

    async def _serve(self) -> None:
        server = await asyncio.start_server(self._handle, "127.0.0.1", self.listen_port)
        self._ready.set()
        async with server:
            await server.serve_forever()

    def start(self) -> None:
        def _run() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            with contextlib.suppress(asyncio.CancelledError):
                self._loop.run_until_complete(self._serve())

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("fault proxy did not start listening in time")

    def stop(self) -> None:
        loop = self._loop
        if loop is not None:
            for task in asyncio.all_tasks(loop):
                loop.call_soon_threadsafe(task.cancel)
        if self._thread is not None:
            self._thread.join(timeout=10)


@dataclass
class _ProxiedSession:
    proxy: _StreamFaultProxy
    proxy_url: str
    server_url: str
    session_id: str
    mock_url: str
    model: str


@pytest.fixture
def proxied_session(mock_llm_server_url: str, tmp_path: Path) -> Iterator[_ProxiedSession]:
    """Boot server + runner with a mock-LLM agent, create a session, front it with the proxy."""
    from omnigent.chat import _start_local_server, _stop_local_server, _wait_for_server

    suffix = uuid.uuid4().hex[:6]
    agent_name = f"stream-gap-{suffix}"
    model = f"mock-stream-gap-{suffix}"
    agent_yaml = tmp_path / f"{agent_name}.yaml"
    agent_yaml.write_text(
        yaml.safe_dump(
            {
                "name": agent_name,
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": model,
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{mock_llm_server_url}/v1",
                    },
                },
            }
        )
    )
    reset_mock_llm(mock_llm_server_url)

    saved_env = {
        k: os.environ.get(k)
        for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "PYTHONPATH", "NO_PROXY", "no_proxy")
    }
    os.environ["OPENAI_API_KEY"] = "mock-key"
    os.environ["OPENAI_BASE_URL"] = f"{mock_llm_server_url}/v1"
    existing_pp = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = (
        os.pathsep.join([str(_REPO_ROOT), existing_pp]) if existing_pp else str(_REPO_ROOT)
    )
    for proxy_key in ("NO_PROXY", "no_proxy"):
        parts = [p for p in os.environ.get(proxy_key, "").split(",") if p]
        for host in ("127.0.0.1", "localhost"):
            if host not in parts:
                parts.append(host)
        os.environ[proxy_key] = ",".join(parts)

    server_port = find_free_port()
    server = _start_local_server(agent_yaml, server_port, ephemeral=True)
    proxy: _StreamFaultProxy | None = None
    try:
        _wait_for_server(server_port, server)
        base_url = f"http://127.0.0.1:{server_port}"
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            resp = client.get("/v1/agents", params={"limit": 100})
            resp.raise_for_status()
            agents = resp.json().get("data", [])
            agent_id = next((str(a["id"]) for a in agents if a.get("name") == agent_name), None)
            assert agent_id, f"{agent_name} not registered: {[a.get('name') for a in agents]}"
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agent_id},
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            resp.raise_for_status()
            session_id = str(resp.json()["id"])
            resp = client.patch(f"/v1/sessions/{session_id}", json={"runner_id": server.runner_id})
            resp.raise_for_status()
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                snap = client.get(f"/v1/sessions/{session_id}").json()
                if snap.get("runner_online") in (True, None):
                    break
                time.sleep(0.5)
            else:
                pytest.fail("runner never came online for the session")

        proxy_port = find_free_port()
        proxy = _StreamFaultProxy(server_port, proxy_port)
        proxy.start()
        yield _ProxiedSession(
            proxy=proxy,
            proxy_url=f"http://127.0.0.1:{proxy_port}",
            server_url=base_url,
            session_id=session_id,
            mock_url=mock_llm_server_url,
            model=model,
        )
    finally:
        if proxy is not None:
            proxy.stop()
        _stop_local_server(server)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _build_repl_env(tmp_home: Path) -> dict[str, str]:
    """Env for the spawned ``omnigent attach`` REPL (pure client)."""
    from tests.e2e.omnigent._pexpect_harness import ensure_repl_test_theme_env

    sdk_paths = [
        str(_REPO_ROOT / "sdks" / "python-client"),
        str(_REPO_ROOT / "sdks" / "ui"),
    ]
    existing_pp = os.environ.get("PYTHONPATH", "")
    merged_pp = (
        os.pathsep.join([*sdk_paths, existing_pp]) if existing_pp else os.pathsep.join(sdk_paths)
    )
    config_home = tmp_home / ".omnigent"
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text(
        "auto_open_conversation: false\ntui:\n  theme: dark\n",
    )
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_home),
            "OMNIGENT_CONFIG_HOME": str(config_home),
            "OMNIGENT_DATA_DIR": str(tmp_home / "data"),
            "OMNIGENT_SKIP_ONBOARD": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
            "PYTHONPATH": merged_pp,
            "TERM": "xterm-256color",
            "LINES": "40",
            "COLUMNS": "120",
            "PROMPT_TOOLKIT_NO_CPR": "1",
        }
    )
    for k in list(env):
        if k.startswith("DATABRICKS_"):
            env.pop(k, None)
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE", "CLAUDECODE", "CODEX"):
        env.pop(k, None)
    return ensure_repl_test_theme_env(env)


def _watch(screen: TerminalScreen, seconds: float) -> str:
    """Keep rendering the REPL's output for *seconds*; return the visible screen."""
    with contextlib.suppress(TimeoutError):
        screen.wait_for(lambda _text: False, timeout=seconds, what="nothing")
    return screen.text()


def _clean_exit(child: Any) -> None:
    """Best-effort clean exit of the REPL."""
    try:
        child.sendcontrol("d")
        child.expect(pexpect.EOF, timeout=10)
    except pexpect.ExceptionPexpect:
        pass
    if child.isalive():
        child.terminate(force=True)


def _stored_reply(server_url: str, session_id: str, marker: str) -> bool:
    """Whether the server has saved an item containing *marker* (read directly, not proxied)."""
    with httpx.Client(base_url=server_url, timeout=30.0) as client:
        resp = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
    return marker in resp.text


@pytest.mark.parametrize("cut", ["before_first_token", "mid_reply", "finished_during_catch_up"])
def test_repl_shows_reply_that_landed_while_stream_was_down(
    proxied_session: _ProxiedSession,
    tmp_path: Path,
    cut: str,
) -> None:
    """Cut the stream mid-turn and fail reopens; the whole reply must end up on screen once.

    ``before_first_token``: the reply is held 6 s, the cut comes at +2 s, and
    reopens fail until the reply is saved. ``mid_reply``: the reply streams word
    by word, the cut comes once its first words are on screen, and reopens fail
    until it is saved. ``finished_during_catch_up``: as ``mid_reply``, but the
    stream reopens while the reply is still streaming, and the REPL's catch-up
    read is held until the reply is saved, so live text queues behind it.
    """
    sess = proxied_session
    token = uuid.uuid4().hex[:8]
    first, last = f"GAP_START_{token}", f"GAP_END_{token}"
    words = " ".join(f"w{i}" for i in range(60 if cut == "finished_during_catch_up" else 30))
    response: dict[str, object] = {"text": f"{first} {words} {last}"}
    if cut == "before_first_token":
        response["delay"] = 6.0
    else:
        response.update(stream=True, chunk_delay=0.3)
    configure_mock_llm(sess.mock_url, [response], key=sess.model)
    env = _build_repl_env(tmp_path / "home")
    child = pexpect.spawn(
        sys.executable,
        # ``-m omnigent`` runs ``main()``, the installed ``omnigent`` entry point.
        ["-m", "omnigent", "attach", sess.session_id, "--server", sess.proxy_url],
        env=env,
        cwd=str(_REPO_ROOT),
        encoding="utf-8",
        codec_errors="replace",
        timeout=120,
        # Tall enough that reconnect logging can't scroll the reply away.
        dimensions=(200, 120),
    )
    screen = TerminalScreen(child)
    try:
        screen.wait_for(lambda text: "❯" in text, timeout=90, what="the REPL prompt")
        child.send(f"please answer {token}\r")
        if cut == "before_first_token":
            _watch(screen, _CUT_AFTER_S)
        else:
            screen.wait_for(lambda text: first in text, timeout=60, what="the reply's first words")
            assert last not in screen.text(), "the reply finished before the cut"
        sess.proxy.cut_streams_and_fail_reopens()
        if cut == "finished_during_catch_up":
            _watch(screen, 1.5)
            opens = sess.proxy.stream_opens
            sess.proxy.hold_item_reads()
            sess.proxy.allow_reopens()
            deadline = time.monotonic() + 20.0
            while sess.proxy.stream_opens == opens:
                assert time.monotonic() < deadline, "the REPL never reopened the stream"
                _watch(screen, 0.2)
            # Give a catch-up read time to reach the proxy, where it is held.
            _watch(screen, 1.0)
            assert not _stored_reply(sess.server_url, sess.session_id, last), (
                "the reply finished before the stream reopened"
            )
        deadline = time.monotonic() + 60.0
        while not _stored_reply(sess.server_url, sess.session_id, last):
            assert time.monotonic() < deadline, "the reply was never saved on the server"
            _watch(screen, 0.5)
        if cut != "finished_during_catch_up":
            assert last not in screen.text(), "the reply reached the screen while reopens failed"
        _watch(screen, 2.0)
        sess.proxy.release_item_reads()
        sess.proxy.allow_reopens()
        # The REPL's reopen backoff is up to 5 s.
        with contextlib.suppress(TimeoutError):
            screen.wait_for(lambda text: last in text, timeout=20, what="the whole reply")
        text = _watch(screen, 3.0)

        assert sess.proxy.cuts >= 1, "no live stream was cut; the fault was not injected"
        assert sess.proxy.rejected_opens >= 1, "no stream reopen was rejected with 502"
        counts = (text.count(first), text.count(last))
        assert counts == (1, 1), (
            f"the reply saved on the server is on screen as (start, end) = {counts}, "
            f"expected exactly once.\nScreen:\n{text}"
        )
        # Every word in between, once and in order, so no part of the reply is lost or repeated.
        shown_words = re.findall(r"\bw(\d+)\b", text[text.index(first) : text.index(last)])
        assert shown_words == [str(i) for i in range(len(words.split()))], (
            f"the reply's words are not all on screen exactly once.\nScreen:\n{text}"
        )
        if cut == "finished_during_catch_up":
            assert sess.proxy.held_reads > 0, "no catch-up read was held; the race was not driven"
    finally:
        _clean_exit(child)
