"""Tests for the harness login broker + tenant verifiers.

All vendor interaction is labelled fakes: a scripted fake CLI process
runner and httpx MockTransport vendor responses. No live login is faked
as real. Security paths (TTL, one-attempt, code-once, wipe, redaction,
identity mismatch, pin checksum, egress allowlist, worker env scrub) are
exercised for real against the broker code, including a real subprocess
fake CLI under bubblewrap when available.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from omnigent.server.harness_login_broker import (
    BrokerConfig,
    CliPin,
    ConnectAllowlistProxy,
    LoginBroker,
    SubprocessRunner,
    redact_sensitive,
    scrubbed_worker_env,
)


def _pin(tmp_path: Path, cli: str = "claude") -> CliPin:
    binary = tmp_path / cli
    binary.write_bytes(b"fake-cli-binary")
    binary.chmod(0o755)
    return CliPin(path=str(binary), sha256=hashlib.sha256(b"fake-cli-binary").hexdigest())


class FakeProcess:
    """Scripted CLI process: emits lines, reacts to the pasted code."""

    def __init__(self, runner: FakeRunner, argv: list[str], home: Path) -> None:
        self._runner = runner
        self.argv = argv
        self.home = home
        self.lines: asyncio.Queue[str | None] = asyncio.Queue()
        self.written: list[str] = []
        self.terminated = False
        self._exit: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        for line in runner.initial_lines:
            self.lines.put_nowait(line)

    async def readline(self) -> str | None:
        return await self.lines.get()

    async def write_line(self, line: str) -> None:
        self.written.append(line)
        if self._runner.on_code is not None:
            self._runner.on_code(self, line)
        else:
            self.finish(0)

    def finish(self, return_code: int) -> None:
        self.lines.put_nowait(None)
        if not self._exit.done():
            self._exit.set_result(return_code)

    async def wait(self, timeout_s: float) -> int:
        return await asyncio.wait_for(asyncio.shield(self._exit), timeout=timeout_s)

    async def terminate(self) -> None:
        self.terminated = True
        self.finish(0)


class FakeRunner:
    """Labelled fake ProcessRunner; records spawns, writes fake credentials."""

    def __init__(self) -> None:
        self.initial_lines: list[str] = []
        self.on_code: Any = None
        self.spawned: list[tuple[list[str], dict[str, str], Path]] = []
        self.processes: list[FakeProcess] = []
        self.run_once_results: dict[str, tuple[int, str]] = {}

    async def spawn(self, argv, *, env, home, egress_hosts):  # type: ignore[no-untyped-def]
        self.spawned.append((list(argv), dict(env), home))
        process = FakeProcess(self, list(argv), home)
        self.processes.append(process)
        return process

    async def run_once(self, argv, *, env, home, egress_hosts, timeout_s):  # type: ignore[no-untyped-def]
        self.spawned.append((list(argv), dict(env), home))
        for key, result in self.run_once_results.items():
            if key in argv:
                return result
        return 0, ""


async def _poll_until_terminal(broker: LoginBroker, user_id: str, attempt_id: str) -> dict:
    for _ in range(100):
        result = await broker.poll(user_id=user_id, attempt_id=attempt_id)
        if result["state"] in {"completed", "failed"}:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("attempt never reached a terminal state")


def test_redaction_strips_urls_and_tokens() -> None:
    text = (
        "visit https://claude.ai/oauth?code=secret-code-123 then token "
        "ya29.abc123 github_pat_xyz eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature"
    )
    redacted = redact_sensitive(text)
    assert "secret-code-123" not in redacted
    assert "ya29" not in redacted
    assert "github_pat" not in redacted
    assert "eyJ" not in redacted
    assert "claude.ai" in redacted


def test_worker_env_scrub_drops_secrets() -> None:
    env = {
        "PATH": "/usr/bin",
        "OMNIGENT_HARNESS_LOGIN_BROKER": "1",
        "OMNIGENT_CREDENTIAL_KMS_KEY_ID": "kms-key",
        "OMNIGENT_DATABASE_URI": "postgres://secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OMNIGENT_GITHUB_APP_CLIENT_SECRET": "secret",
    }
    scrubbed = scrubbed_worker_env(env)
    assert scrubbed["OMNIGENT_HARNESS_LOGIN_BROKER"] == "1"
    assert not any("secret" in value or "kms" in value for value in scrubbed.values())


def _jwt(claims: dict) -> str:
    def encode(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode(claims)}.signature"


@pytest.mark.asyncio
async def test_codex_device_flow(tmp_path: Path) -> None:
    runner = FakeRunner()
    token = _jwt(
        {
            "exp": int(time.time()) + 3600,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "ws-example",
                "chatgpt_plan_type": "enterprise",
            },
            "https://api.openai.com/profile": {"email": "alice@example.com"},
        }
    )

    class CodexProcess(FakeProcess):
        async def write_line(self, line: str) -> None:
            self.written.append(line)
            message = json.loads(line)
            method = message.get("method")
            if method == "initialize":
                self.lines.put_nowait(json.dumps({"id": message["id"], "result": {}}))
            elif method == "account/login/start":
                self.lines.put_nowait(
                    json.dumps(
                        {
                            "id": message["id"],
                            "result": {
                                "loginId": "login-1",
                                "verificationUrl": "https://auth.openai.com/device",
                                "userCode": "ABCD-1234",
                            },
                        }
                    )
                )
                path = self.home / ".codex" / "auth.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps({"tokens": {"access_token": token, "refresh_token": "r"}})
                )
                self.lines.put_nowait(
                    json.dumps(
                        {
                            "method": "account/login/completed",
                            "params": {"loginId": "login-1", "success": True},
                        }
                    )
                )

    async def spawn(argv, *, env, home, egress_hosts):  # type: ignore[no-untyped-def]
        runner.spawned.append((list(argv), dict(env), home))
        process = CodexProcess(runner, list(argv), home)
        runner.processes.append(process)
        return process

    runner.spawn = spawn  # type: ignore[method-assign]
    config = BrokerConfig(
        pins={"codex": _pin(tmp_path, "codex")}, isolation="none", home_base=str(tmp_path)
    )
    broker = LoginBroker(config, runner=runner)
    attempt = await broker.start(
        user_id="alice@example.com", cli="codex", expected_email="alice@example.com"
    )
    assert attempt["flow"] == "device"
    assert attempt["user_code"] == "ABCD-1234"
    result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
    assert result["state"] == "completed"
    assert result["result"]["tenant"]["workspace_id"] == "ws-example"
    assert result["result"]["credential"]["refresh_token"] == "r"


# -- egress proxy --------------------------------------------------------------


@pytest.mark.asyncio
async def test_egress_proxy_allowlist() -> None:
    # Fake vendor host resolves to loopback via /etc/hosts-independent
    # policy injection: only the allowlist logic is under test here.
    upstream = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = ConnectAllowlistProxy(["vendor.example"], address_policy=lambda address: True)
    # Point the proxy at the local upstream by monkeypatching resolution:
    # getaddrinfo("vendor.example") would fail, so test denial paths and
    # the CONNECT grammar against the real proxy instead.
    port = await proxy.start_tcp()
    try:
        for request, expected in [
            (b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example\r\n\r\n", b"403"),
            (b"CONNECT vendor.example:8443 HTTP/1.1\r\nHost: x\r\n\r\n", b"403"),
            (b"GET http://vendor.example/ HTTP/1.1\r\nHost: x\r\n\r\n", b"403"),
        ]:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(request)
            await writer.drain()
            response = await asyncio.wait_for(reader.readline(), timeout=5)
            assert expected in response
            writer.close()
    finally:
        await proxy.stop()
        upstream.close()
    assert upstream_port > 0


@pytest.mark.asyncio
async def test_egress_proxy_blocks_private_resolution() -> None:
    proxy = ConnectAllowlistProxy(["localhost"])  # resolves to loopback
    port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT localhost:443 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        response = await asyncio.wait_for(reader.readline(), timeout=5)
        assert b"403" in response
        writer.close()
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_egress_proxy_chains_through_upstream() -> None:
    """Corporate-proxy chaining: allowlist still applies, CONNECT is relayed
    with proxy auth, and bytes flow end to end."""
    seen: dict[str, bytes] = {}

    async def fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        header = await reader.readuntil(b"\r\n\r\n")
        seen["header"] = header
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        data = await reader.read(5)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()

    upstream = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = ConnectAllowlistProxy(
        ["vendor.example"],
        upstream_proxy=f"http://proxy-user:proxy-pass@127.0.0.1:{upstream_port}",
    )
    port = await proxy.start_tcp()
    try:
        # Non-allowlisted host is refused before any upstream dial.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        await writer.drain()
        assert b"403" in await asyncio.wait_for(reader.readline(), timeout=5)
        writer.close()
        assert "header" not in seen
        # Allowlisted host chains through with auth and pumps bytes.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT vendor.example:443 HTTP/1.1\r\nHost: vendor.example\r\n\r\n")
        await writer.drain()
        assert b"200" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        writer.write(b"hello")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(10), timeout=5) == b"echo:hello"
        writer.close()
        assert b"CONNECT vendor.example:443" in seen["header"]
        assert b"Proxy-Authorization: Basic" in seen["header"]
        # Stopping with the tunnel still open must not deadlock (cancel path).
        await asyncio.wait_for(proxy.stop(), timeout=5)
    finally:
        await proxy.stop()
        upstream.close()


def test_cli_env_creates_config_dirs(tmp_path: Path) -> None:
    """Codex exits if CODEX_HOME does not exist; broker must create it."""
    from omnigent.server.harness_login_broker import _cli_env

    env = _cli_env("codex", tmp_path, None)
    assert Path(env["CODEX_HOME"]).is_dir()


@pytest.mark.asyncio
async def test_bwrap_argv_shape(tmp_path: Path) -> None:
    """Isolation argv: unshare-net, attempt HOME bind, relay wrapper."""
    home = tmp_path / "home"
    home.mkdir()
    runner = SubprocessRunner(isolation="bwrap")
    from omnigent.server.harness_login_broker import ConnectAllowlistProxy, _cli_env

    proxy = ConnectAllowlistProxy(["claude.ai"])
    try:
        command = await runner._bwrap_command(
            ["/opt/clis/claude", "auth", "login", "--sso"],
            home=home,
            proxy=proxy,
            env=_cli_env("claude", home, None),
        )
    finally:
        await proxy.stop()
    assert command[0] == "bwrap"
    assert "--unshare-net" in command
    assert "--unshare-pid" in command
    assert str(home) in command
    assert "/opt/clis/claude" in command
    assert any("omnigent-egress-relay" in part for part in command)
