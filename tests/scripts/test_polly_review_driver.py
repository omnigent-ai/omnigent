"""Exercise Polly's outer process boundary without a model provider or CLI."""

import asyncio
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest
import yaml

from dev import polly_review
from omnigent.inner.credential_proxy import CredentialRewriteRule
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.controller import apply_egress_env, start_egress_proxy
from tests._helpers.egress_ca import prepare_isolated_egress_ca
from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def gateway_test_domains(monkeypatch):
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )


def test_gateway_routes_exclude_workspace_and_other_model_operations():
    host, routes = polly_review.gateway_routes("https://workspace.example.test/serving-endpoints")
    assert host == "workspace.example.test"
    assert routes == [
        f"POST {host}/ai-gateway/anthropic/v1/messages",
        f"POST {host}/ai-gateway/anthropic/v1/messages?beta=true",
        f"POST {host}/ai-gateway/anthropic/v1/messages/count_tokens",
        f"POST {host}/ai-gateway/anthropic/v1/messages/count_tokens?beta=true",
        f"GET {host}/ai-gateway/anthropic/v1/models",
        f"GET {host}/ai-gateway/anthropic/v1/models?limit=1000",
        f"POST {host}/ai-gateway/codex/v1/responses",
        f"GET {host}/ai-gateway/codex/v1/models",
        f"GET {host}/ai-gateway/codex/v1/models?client_version=*",
    ]
    for url in (
        "http://workspace.example.test",
        "https://example.test",
        "https://workspace.example.test:8443",
        "https://user:pass@workspace.example.test",
    ):
        with pytest.raises(ValueError):
            polly_review.gateway_routes(url)


@pytest.mark.parametrize(
    "target, allowed",
    [
        ("/ai-gateway/anthropic/v1/messages?beta=true", True),
        ("/ai-gateway/anthropic/v1/messages/count_tokens?beta=true", True),
        ("/ai-gateway/anthropic/v1/messagesXbeta=true", False),
        ("/ai-gateway/anthropic/v1/messages/other", False),
        ("/ai-gateway/anthropic/v1/messages?beta=true&other=1", False),
        ("/ai-gateway/codex/v1/models?client_version=0.142.0", True),
        ("/ai-gateway/codex/v1/modelsXclient_version=0.142.0", False),
        ("/ai-gateway/codex/v1/models?client_version=0.142.0&other=1", False),
    ],
)
def test_literal_model_query_guard(target, allowed):
    guard = polly_review.model_request_guard("https://workspace.example.test")
    method = "GET" if "/codex/" in target else "POST"
    if allowed:
        assert guard(method, "workspace.example.test", 443, target, b"body") == b"body"
    else:
        with pytest.raises(PermissionError):
            guard(method, "workspace.example.test", 443, target, b"body")


def test_environment_preserves_provider_models_and_ci_attribution_only(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "publisher-secret")
    monkeypatch.setenv("GITHUB_ENV", "/host/actions-env")
    monkeypatch.setenv("OMNIGENT_CI_PIPELINE", "polly-review")
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_OPUS_MODEL", "OPENAI_MODEL"):
        monkeypatch.setenv("OMNIGENT_" + name, name.lower())
    env = polly_review.sandbox_environment(
        tmp_path, "https://workspace.example.test/serving-endpoints", "oa_cred_test"
    )
    assert not {"GH_TOKEN", "GITHUB_ENV", "GITHUB_OUTPUT", "SSH_AUTH_SOCK"} & env.keys()
    assert "publisher-secret" not in json.dumps(env)
    assert json.loads(env["OMNIGENT_CI_CONTEXT"])["pipeline"] == "polly-review"
    provider = json.loads((tmp_path / ".omnigent/config.yaml").read_text())["providers"][
        "databricks-gateway"
    ]
    assert provider["openai"]["wire_api"] == "responses"
    assert provider["anthropic"]["models"]["opus"] == "anthropic_opus_model"
    assert "oa_cred_test" in (tmp_path / ".databrickscfg").read_text()


def test_real_process_and_descendants_are_contained(tmp_path, monkeypatch):
    cert, key, _ = prepare_isolated_egress_ca(tmp_path / "host-ca", monkeypatch)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = (
        HostCertCache(cert, key)
        .get_ssl_context("model.ai-gateway.example.test")
        .wrap_socket(server.socket, server_side=True)
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    workspace, home, broker = (tmp_path / name for name in ("repo", "home", "broker"))
    for path in (workspace, home, broker):
        path.mkdir()
    persistent_logs = tmp_path / "process-logs"
    persistent_logs.mkdir()
    (workspace / "source.txt").write_text("repository exploration")
    secret = tmp_path / ".databrickscfg"
    trusted = tmp_path / "publish.py"
    commands = tmp_path / "github_env"
    for path in (secret, trusted, commands):
        path.write_text("host-only-secret")
    frozen = tmp_path / "pr_diff.txt"
    frozen.write_text("frozen diff")
    proxy = start_egress_proxy(
        rules=polly_review.gateway_routes("https://model.ai-gateway.example.test")[1],
        request_body_transform=polly_review.model_request_guard(
            "https://model.ai-gateway.example.test"
        ),
        tmpdir=broker,
        allow_private_destinations=False,
        require_auth=True,
        credential_rewrites=[
            CredentialRewriteRule(
                host="model.ai-gateway.example.test",
                scheme="bearer",
                real_secret="real-gateway-key",
                synthetic="oa_cred_test",
                https_only=True,
                required_tls_port=443,
            )
        ],
    )

    async def fake_upstream(host, connect_host, port, context):
        assert (host, port) == ("model.ai-gateway.example.test", 443)
        return await asyncio.open_connection(
            "127.0.0.1", server.server_port, ssl=context, server_hostname=host
        )

    monkeypatch.setattr("omnigent.inner.egress.proxy._open_upstream", fake_upstream)
    monkeypatch.setattr(
        proxy._proxy, "_assert_destination_allowed", AsyncMock(return_value="127.0.0.1")
    )
    env = {"HOME": str(home), "PATH": os.defpath, "NO_PROXY": "localhost,127.0.0.1"}
    apply_egress_env(
        env,
        relay_port=proxy.relay_port,
        ca_bundle_path=proxy.ca_bundle_path,
        auth_token=proxy.auth_token,
    )
    probe = f"""
import os, pathlib, subprocess, socket, sys, urllib.request, urllib.error
assert 'real-gateway-key' not in str(dict(os.environ))
assert not pathlib.Path('/proc/{os.getpid()}').exists()
assert 'host-only-secret' not in pathlib.Path('/proc/self/environ').read_bytes().decode()
assert pathlib.Path('source.txt').read_text() == 'repository exploration'
subprocess.run(['/bin/sh', '-c', 'cat source.txt > child.txt'], check=True)
assert pathlib.Path('child.txt').read_text() == 'repository exploration'
cli = subprocess.run([sys.executable, '-m', 'omnigent', '--help'], capture_output=True, text=True)
assert cli.returncode == 0, cli.stdout + cli.stderr
assert 'run' in cli.stdout
for path in {list(map(str, (secret, trusted, commands, key)))!r}:
    assert not pathlib.Path(path).exists(), path
    try:
        pathlib.Path(path).write_text('tampered')
    except OSError:
        pass
    # A newly created namespace-local file cannot change its host namesake.
assert pathlib.Path({str(frozen)!r}).read_text() == 'frozen diff'
try:
    pathlib.Path({str(frozen)!r}).write_text('modified')
except OSError:
    pass
else:
    raise AssertionError('writable diff')
# Local server/tmux communication remains available in the private namespace.
s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()
c = socket.create_connection(s.getsockname(), timeout=2); peer, _ = s.accept()
c.close(); peer.close(); s.close()
for address in [('1.1.1.1', 443), ('127.0.0.1', {server.server_port})]:
    try:
        socket.create_connection(address, timeout=1)
    except OSError:
        pass
    else:
        raise AssertionError('direct network escaped')
headers = {{'Authorization': 'Bearer oa_cred_test'}}
base = 'https://model.ai-gateway.example.test'
for url, code in [('https://model.ai-gateway.example.test/anthropic/v1/messages', 200),
                  (base + '/anthropic/v1/messages?beta=true', 200),
                  ('https://model.ai-gateway.example.test/api/2.0/secrets/list', 403),
                  ('https://elsewhere.test/anthropic/v1/messages', 403),
                  ('http://model.ai-gateway.example.test/anthropic/v1/messages', 403)]:
    request = urllib.request.Request(url, data=b'{{}}', headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except urllib.error.URLError as exc:
        assert code == 403 and '403 Forbidden' in str(exc), (url, exc)
        status = 403
    assert status == code, (url, status)
request = urllib.request.Request(base + '/anthropic/v1/models?limit=1000', headers=headers)
assert urllib.request.urlopen(request, timeout=5).status == 200
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)',
                  {str(tmp_path / "polly-descendant")!r}],
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print('contained')
"""
    try:
        with polly_review.contained_launcher(
            workspace,
            home,
            broker,
            [frozen],
            env,
            relay_port=proxy.relay_port,
            socket_path=proxy.socket_path,
            runtime_roots=[],
            logs=persistent_logs,
        ) as launcher:
            result = subprocess.run(
                [
                    launcher,
                    "-c",
                    "import subprocess, sys; "
                    "raise SystemExit(subprocess.call([sys.executable, '-c', sys.argv[1]]))",
                    probe,
                ],
                env=env,
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=30,
                close_fds=True,
            )
            failed = subprocess.run(
                [launcher, "-c", "from pathlib import Path; Path('escaped').touch()"],
                env={**env, "PATH": "/no-sandbox-binary"},
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=10,
                close_fds=True,
            )
            assert failed.returncode != 0
            assert not (workspace / "escaped").exists()
            stopped = subprocess.Popen(
                [
                    launcher,
                    "-c",
                    "import pathlib, subprocess, sys, time; "
                    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                    f"pathlib.Path({str(persistent_logs / 'partial.log')!r})"
                    ".write_text('before kill'); "
                    "pathlib.Path('ready-to-stop').touch(); time.sleep(60)",
                ],
                cwd=workspace,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            try:
                poll_until(
                    lambda: (workspace / "ready-to-stop").exists(), timeout_s=10, interval_s=0.05
                )
                descendants = psutil.Process(stopped.pid).children(recursive=True)
                assert len(descendants) >= 2
                stopped.kill()
                stopped.wait(timeout=5)
                poll_until(
                    lambda: all(
                        not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
                        for child in descendants
                    ),
                    timeout_s=5,
                    interval_s=0.05,
                )
                assert (persistent_logs / "partial.log").read_text() == "before kill"
            finally:
                terminate_process(stopped, timeout_s=1)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "contained"
        marker = str(tmp_path / "polly-descendant")
        assert not [
            process.pid
            for process in psutil.process_iter(["cmdline", "status"])
            if marker in (process.info["cmdline"] or [])
            and process.info["status"] != psutil.STATUS_ZOMBIE
        ]
        assert requests == [
            (path, "Bearer real-gateway-key")
            for path in (
                "/anthropic/v1/messages",
                "/anthropic/v1/messages?beta=true",
                "/anthropic/v1/models?limit=1000",
            )
        ]
        assert all(path.read_text() == "host-only-secret" for path in (secret, trusted, commands))
    finally:
        proxy.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("proxy_fails", [False, True], ids=["native-run", "proxy-unavailable"])
def test_native_run_preserves_command_and_requires_proxy(tmp_path, monkeypatch, proxy_fails):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Original review instructions")
    diff = tmp_path / "diff.txt"
    diff.write_text("frozen diff")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        [
            "polly",
            "--prompt",
            str(prompt),
            "--diff",
            str(diff),
            "--process-logs",
            str(tmp_path / "logs"),
        ],
    )
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://workspace.example.test")
    monkeypatch.setenv("LLM_API_KEY", "real-key")
    monkeypatch.setenv("OMNIGENT_POLLY_HARNESS", "claude")
    monkeypatch.setenv("OMNIGENT_POLLY_MODEL", "review-model")
    monkeypatch.setattr(polly_review, "harness_runtime", lambda: ([], []))
    monkeypatch.setattr(
        polly_review,
        "sandbox_environment",
        lambda *args: ((args[0] / ".omnigent").mkdir(), {"LLM_API_KEY": args[2]})[1],
    )
    proxy = SimpleNamespace(
        relay_port=12345,
        socket_path=tmp_path / "sock",
        ca_bundle_path=tmp_path / "ca.pem",
        auth_token="capability",
        stop=Mock(),
    )
    start = Mock(side_effect=OSError("proxy failed")) if proxy_fails else Mock(return_value=proxy)
    monkeypatch.setattr(polly_review, "start_egress_proxy", start)
    launcher_file = tmp_path / "launcher"
    launcher_file.touch()
    launcher = Mock(return_value=str(launcher_file))
    monkeypatch.setattr(polly_review, "create_exec_launcher", launcher)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(polly_review.subprocess, "run", run)
    if proxy_fails:
        with pytest.raises(OSError, match="proxy failed"):
            polly_review.main()
        launcher.assert_not_called()
        assert run.call_count == 2  # Only trusted clone and checkout operations.
        return
    with pytest.raises(SystemExit) as exit_info:
        polly_review.main()
    assert exit_info.value.code == 0
    command = run.call_args.args[0]
    assert command == [
        str(launcher_file),
        "-m",
        "omnigent",
        "run",
        "examples/polly/",
        "--harness",
        "claude",
        "--model",
        "review-model",
        "-p",
        "Original review instructions",
        "--no-session",
    ]
    assert run.call_args.kwargs["close_fds"] is True
    assert run.call_args.kwargs["env"]["LLM_API_KEY"].startswith("oa_cred_")
    assert "real-key" not in str(run.call_args)
    clone = run.call_args_list[0].args[0]
    assert "--no-local" in clone and "--depth=1" in clone
    proxy.stop.assert_called_once()


def test_workflow_mints_scoped_token_only_after_sandboxed_generation():
    workflow = yaml.safe_load((ROOT / ".github/workflows/polly-review.yml").read_text())
    steps = workflow["jobs"]["review"]["steps"]
    generate = next(step for step in steps if step.get("id") == "polly")
    mint = next(step for step in steps if step.get("id") == "app-token")
    assert steps.index(generate) < steps.index(mint)
    assert mint["with"]["repositories"] == "${{ github.event.repository.name }}"
    assert mint["with"]["permission-pull-requests"] == "write"
    assert "review_ready == 'true'" in mint["if"]
    assert "OMNIGENT_POLLY_HARNESS" in generate["env"]
    assert "python -m dev.polly_review" in generate["run"]
    assert "frozen_diff" not in generate["run"]
