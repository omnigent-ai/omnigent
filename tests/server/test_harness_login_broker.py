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
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.server.harness_login_broker import (
    BrokerConfig,
    BrokerError,
    CliPin,
    ConnectAllowlistProxy,
    LocalBrokerClient,
    LoginBroker,
    SubprocessBrokerClient,
    SubprocessRunner,
    redact_sensitive,
    scrubbed_worker_env,
)
from omnigent.server.harness_login_verifiers import (
    HarnessTenantVerifier,
    parse_claude_auth_status,
    parse_copilot_user,
    parse_google_tokeninfo,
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


def _claude_broker(tmp_path: Path, runner: FakeRunner, **config_kwargs: Any) -> LoginBroker:
    config = BrokerConfig(
        pins={"claude": _pin(tmp_path)}, isolation="none", home_base=str(tmp_path), **config_kwargs
    )
    return LoginBroker(config, runner=runner)


def _script_claude(
    runner: FakeRunner, *, email: str = "alice@example.com", org_id: str = "org-example"
) -> None:
    runner.initial_lines = ["Open https://claude.ai/oauth/authorize?code_challenge=xyz to sign in"]

    def on_code(process: FakeProcess, code: str) -> None:
        path = process.home / ".claude" / ".credentials.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "claude-access",
                        "refreshToken": "claude-refresh",
                        "expiresAt": (time.time() + 3600) * 1000,
                        "subscriptionType": "enterprise",
                    }
                }
            )
        )
        process.finish(0)

    runner.on_code = on_code
    runner.run_once_results["status"] = (
        0,
        json.dumps(
            {
                "loggedIn": True,
                "authMethod": "oauth",
                "email": email,
                "organizationId": org_id,
                "subscriptionType": "enterprise",
            }
        ),
    )


async def _poll_until_terminal(broker: LoginBroker, user_id: str, attempt_id: str) -> dict:
    for _ in range(100):
        result = await broker.poll(user_id=user_id, attempt_id=attempt_id)
        if result["state"] in {"completed", "failed"}:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("attempt never reached a terminal state")


@pytest.mark.asyncio
async def test_claude_paste_code_flow_harvests_and_wipes(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner)
    broker = _claude_broker(tmp_path, runner)
    attempt = await broker.start(
        user_id="alice@example.com", cli="claude", expected_email="alice@example.com"
    )
    assert attempt["state"] == "awaiting_code"
    assert attempt["verification_url"].startswith("https://claude.ai/")
    home = runner.spawned[0][2]
    assert home.stat().st_mode & 0o777 == 0o700
    # CLI env is built from scratch: no server secrets inherited.
    assert "OMNIGENT_CREDENTIAL_KMS_KEY_ID" not in runner.spawned[0][1]
    assert runner.spawned[0][1]["DISABLE_AUTOUPDATER"] == "1"

    await broker.submit_code(
        user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="auth-code-1"
    )
    result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
    assert result["state"] == "completed"
    assert result["result"]["tenant"]["organization_id"] == "org-example"
    assert result["result"]["email"] == "alice@example.com"
    assert result["result"]["credential"]["claudeAiOauth"]["accessToken"] == "claude-access"
    assert not home.exists(), "attempt HOME must be wiped after harvest"
    # Result is consumed exactly once.
    with pytest.raises(BrokerError):
        await broker.poll(user_id="alice@example.com", attempt_id=attempt["attempt_id"])


@pytest.mark.asyncio
async def test_code_accepted_once_and_one_attempt_per_user(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner)
    broker = _claude_broker(tmp_path, runner)
    attempt = await broker.start(user_id="alice@example.com", cli="claude")
    with pytest.raises(BrokerError, match="already active"):
        await broker.start(user_id="alice@example.com", cli="claude")
    # Another user cannot touch Alice's attempt.
    with pytest.raises(BrokerError, match="not found"):
        await broker.submit_code(
            user_id="bob@example.com", attempt_id=attempt["attempt_id"], code="x"
        )
    await broker.submit_code(
        user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="code-1"
    )
    with pytest.raises(BrokerError):
        await broker.submit_code(
            user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="code-2"
        )
    assert runner.processes[0].written == ["code-1"]


@pytest.mark.asyncio
async def test_identity_mismatch_rejected_and_wiped(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner, email="mallory@example.com")
    broker = _claude_broker(tmp_path, runner)
    attempt = await broker.start(
        user_id="alice@example.com", cli="claude", expected_email="alice@example.com"
    )
    home = runner.spawned[0][2]
    await broker.submit_code(
        user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="code"
    )
    result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
    assert result["state"] == "failed"
    assert "does not match" in result["error"]
    assert "result" not in result
    assert not home.exists()


@pytest.mark.asyncio
async def test_ttl_expiry_and_rate_limit(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner)
    now = [1000.0]
    config = BrokerConfig(
        pins={"claude": _pin(tmp_path)},
        isolation="none",
        home_base=str(tmp_path),
        attempt_ttl_s=300,
        rate_limit_starts=2,
        rate_limit_window_s=600,
    )
    broker = LoginBroker(config, runner=runner, clock=lambda: now[0])
    attempt = await broker.start(user_id="alice@example.com", cli="claude")
    home = runner.spawned[0][2]
    now[0] += 301
    with pytest.raises(BrokerError, match="not found"):
        await broker.poll(user_id="alice@example.com", attempt_id=attempt["attempt_id"])
    assert not home.exists(), "expired attempt HOME must be wiped"
    assert runner.processes[0].terminated

    second = await broker.start(user_id="alice@example.com", cli="claude")
    await broker.cancel(user_id="alice@example.com", attempt_id=second["attempt_id"])
    with pytest.raises(BrokerError, match="too many"):
        await broker.start(user_id="alice@example.com", cli="claude")


@pytest.mark.asyncio
async def test_pin_checksum_mismatch_fails_closed(tmp_path: Path) -> None:
    runner = FakeRunner()
    bad_pin = CliPin(path=str(tmp_path / "claude"), sha256="0" * 64)
    (tmp_path / "claude").write_bytes(b"tampered")
    (tmp_path / "claude").chmod(0o755)
    broker = LoginBroker(
        BrokerConfig(pins={"claude": bad_pin}, isolation="none", home_base=str(tmp_path)),
        runner=runner,
    )
    with pytest.raises(BrokerError, match="checksum"):
        await broker.start(user_id="alice@example.com", cli="claude")
    assert runner.spawned == []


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
        "OMNIGENT_GITHUB_APP_CLIENT_ID": "client-id",
    }
    scrubbed = scrubbed_worker_env(env)
    assert scrubbed["OMNIGENT_HARNESS_LOGIN_BROKER"] == "1"
    assert scrubbed["OMNIGENT_COPILOT_GITHUB_CLIENT_ID"] == "client-id"
    assert not any("secret" in value or "kms" in value for value in scrubbed.values())


@pytest.mark.asyncio
async def test_antigravity_flow_attests_domain(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.initial_lines = ["https://accounts.google.com/o/oauth2/auth?state=xyz"]

    def on_code(process: FakeProcess, code: str) -> None:
        path = process.home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "auth_method": "oauth",
                    "token": {
                        "access_token": "agy-access",
                        "refresh_token": "agy-refresh",
                        "expiry": "2999-01-01T00:00:00Z",
                    },
                }
            )
        )
        process.finish(0)

    runner.on_code = on_code

    def vendor(request: httpx.Request) -> httpx.Response:
        if "tokeninfo" in str(request.url):
            return httpx.Response(200, json={"email": "alice@example.com", "hd": "example.com"})
        return httpx.Response(
            200, json={"cloudaicompanionProject": "example-project", "currentTier": {"id": "x"}}
        )

    config = BrokerConfig(
        pins={"antigravity": _pin(tmp_path, "agy")}, isolation="none", home_base=str(tmp_path)
    )
    broker = LoginBroker(config, runner=runner, transport=httpx.MockTransport(vendor))
    attempt = await broker.start(
        user_id="alice@example.com", cli="antigravity", expected_email="alice@example.com"
    )
    assert runner.spawned[0][1]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    await broker.submit_code(
        user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="code"
    )
    result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
    assert result["state"] == "completed"
    assert result["result"]["tenant"]["domain"] == "example.com"
    assert result["result"]["tenant"]["gcp_project"] == "example-project"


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


@pytest.mark.asyncio
async def test_copilot_device_flow_and_seat_org(tmp_path: Path) -> None:
    polls = {"count": 0}

    def vendor(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/login/device/code"):
            return httpx.Response(
                200,
                json={
                    "device_code": "device-1",
                    "user_code": "WXYZ-9876",
                    "verification_uri": "https://github.com/login/device",
                    "interval": 0,
                },
            )
        if url.endswith("/login/oauth/access_token"):
            polls["count"] += 1
            if polls["count"] == 1:
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(
                200,
                json={
                    "access_token": "ghu_example",
                    "refresh_token": "ghr_example",
                    "expires_in": 28800,
                },
            )
        if "copilot_internal" in url:
            return httpx.Response(
                200,
                json={
                    "copilot_plan": "business",
                    "organization_login_list": ["other-org", "example-org"],
                },
            )
        return httpx.Response(200, json={"login": "alice", "email": "alice@example.com"})

    config = BrokerConfig(isolation="none", copilot_client_id="client-id", home_base=str(tmp_path))
    broker = LoginBroker(config, runner=FakeRunner(), transport=httpx.MockTransport(vendor))
    attempt = await broker.start(
        user_id="alice@example.com", cli="copilot", expected_email="alice@example.com"
    )
    assert attempt["user_code"] == "WXYZ-9876"
    result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
    assert result["state"] == "completed"
    assert result["result"]["credential"]["access_token"] == "ghu_example"
    assert result["result"]["tenant"]["organizations"] == ["other-org", "example-org"]


@pytest.mark.asyncio
async def test_refresh_by_cli_seam(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner)
    broker = _claude_broker(tmp_path, runner)
    # Stored-secret shape, as the server-side refresher will pass it.
    credential = {"access_token": "old-access", "refresh_token": "old-refresh"}
    result = await broker.refresh(user_id="alice@example.com", cli="claude", credential=credential)
    assert result["tenant"]["organization_id"] == "org-example"
    # Materialized credential was wiped with the refresh HOME.
    assert not runner.spawned[-1][2].exists()


# -- verifiers ---------------------------------------------------------------


def test_verifier_parsers() -> None:
    assert parse_claude_auth_status({"loggedIn": False}) is None
    tenant = parse_claude_auth_status(
        {"loggedIn": True, "email": "a@example.com", "organization": "Example Inc"}
    )
    assert tenant is not None
    assert tenant["organization_name"] == "Example Inc"
    assert "organization_id" not in tenant  # a name never attests an id
    consumer = parse_google_tokeninfo({"email": "a@gmail.com"})
    assert consumer is not None and "domain" not in consumer
    assert consumer["auth_method"] == "consumer"
    personal = parse_copilot_user({"copilot_plan": "individual"})
    assert personal == {"plan_type": "individual"}


@pytest.mark.asyncio
async def test_verifier_fails_closed_on_vendor_error() -> None:
    def vendor(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad token"})

    verifier = HarnessTenantVerifier(transport=httpx.MockTransport(vendor))
    assert await verifier("claude", {"access_token": "x"}) is None
    assert await verifier("antigravity", {"access_token": "x"}) is None
    assert await verifier("copilot", {"access_token": "x"}) is None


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


# -- real subprocess runner (fake CLI script, real isolation) ------------------

_FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:3] == ["auth", "login"]:
    print("Open https://claude.ai/oauth/authorize?x=1", flush=True)
    code = sys.stdin.readline().strip()
    assert code == "good-code", code
    home = Path(os.environ["HOME"])
    # Isolation evidence: server secret env must not be visible.
    assert "OMNIGENT_CREDENTIAL_KMS_KEY_ID" not in os.environ
    creds = home / ".claude" / ".credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "real-fake-access", "refreshToken": "r",
        "subscriptionType": "enterprise"}}))
elif sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "email": "alice@example.com",
                      "organizationId": "org-example",
                      "subscriptionType": "enterprise"}))
"""


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bwrap is Linux-only")
async def test_real_runner_bwrap_isolation(tmp_path: Path) -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap not installed")
    # Some nested-sandbox VMs cannot create bwrap namespaces at all
    # ("loopback: Failed RTM_NEWADDR"); probe and skip there rather than
    # faking isolation. The argv shape is covered separately below.
    import subprocess

    probe = subprocess.run(
        [
            "bwrap",
            "--ro-bind",
            "/usr",
            "/usr",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "/usr/bin/env",
            "true",
        ],
        capture_output=True,
        timeout=10,
    )
    if probe.returncode != 0:
        pytest.skip(f"bwrap cannot start in this environment: {probe.stderr[:120]!r}")
    cli = tmp_path / "claude"
    cli.write_text(_FAKE_CLAUDE)
    cli.chmod(0o755)
    pin = CliPin(path=str(cli), sha256=hashlib.sha256(cli.read_bytes()).hexdigest())
    os.environ["OMNIGENT_CREDENTIAL_KMS_KEY_ID"] = "should-not-leak"
    try:
        broker = LoginBroker(
            BrokerConfig(pins={"claude": pin}, isolation="bwrap", home_base=str(tmp_path)),
            runner=SubprocessRunner(isolation="bwrap"),
        )
        attempt = await broker.start(
            user_id="alice@example.com", cli="claude", expected_email="alice@example.com"
        )
        await broker.submit_code(
            user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="good-code"
        )
        result = await _poll_until_terminal(broker, "alice@example.com", attempt["attempt_id"])
        assert result["state"] == "completed", result
        assert result["result"]["tenant"]["organization_id"] == "org-example"
    finally:
        del os.environ["OMNIGENT_CREDENTIAL_KMS_KEY_ID"]


@pytest.mark.asyncio
async def test_worker_subprocess_round_trip(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cli = tmp_path / "claude"
    cli.write_text(_FAKE_CLAUDE)
    cli.chmod(0o755)
    pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
    monkeypatch.setenv("OMNIGENT_HARNESS_LOGIN_BROKER", "1")
    monkeypatch.setenv("OMNIGENT_HARNESS_LOGIN_BROKER_CLIS", json.dumps({"claude": pin}))
    monkeypatch.setenv("OMNIGENT_HARNESS_LOGIN_BROKER_ISOLATION", "none")
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_KMS_KEY_ID", "should-not-leak")
    config = BrokerConfig.from_env()
    assert config is not None
    client = SubprocessBrokerClient(config)
    assert client.available_flows() == {"claude": "paste_code"}
    attempt = await client.start(
        user_id="alice@example.com", cli="claude", expected_email="alice@example.com"
    )
    await client.submit_code(
        user_id="alice@example.com", attempt_id=attempt["attempt_id"], code="good-code"
    )
    for _ in range(100):
        result = await client.poll(user_id="alice@example.com", attempt_id=attempt["attempt_id"])
        if result["state"] in {"completed", "failed"}:
            break
        await asyncio.sleep(0.05)
    assert result["state"] == "completed", result
    assert result["result"]["email"] == "alice@example.com"


def test_cli_env_creates_config_dirs(tmp_path: Path) -> None:
    """Codex exits if CODEX_HOME does not exist; broker must create it."""
    from omnigent.server.harness_login_broker import _cli_env

    env = _cli_env("codex", tmp_path, None)
    assert Path(env["CODEX_HOME"]).is_dir()
    env = _cli_env("claude", tmp_path, None)
    assert Path(env["CLAUDE_CONFIG_DIR"]).is_dir()


def test_available_flows_requires_executable_pin(tmp_path: Path) -> None:
    """broker_available must not advertise a pin whose binary is absent."""
    missing = BrokerConfig(pins={"claude": CliPin(path=str(tmp_path / "nope"))}, isolation="none")
    assert missing.available_flows() == {}
    present = tmp_path / "claude"
    present.write_text("#!/bin/sh\n")
    present.chmod(0o755)
    configured = BrokerConfig(
        pins={"claude": CliPin(path=str(present))},
        isolation="none",
        copilot_client_id="client-example",
    )
    assert configured.available_flows() == {"claude": "paste_code", "copilot": "device"}


@pytest.mark.asyncio
async def test_local_client_delegates(tmp_path: Path) -> None:
    runner = FakeRunner()
    _script_claude(runner)
    client = LocalBrokerClient(_claude_broker(tmp_path, runner))
    assert client.available_flows() == {"claude": "paste_code"}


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
