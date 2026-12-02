"""Exercise credential renewal through a real SDK harness and OS sandbox."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import psutil
import pytest
import yaml

from tests._helpers.claude_sdk import claude_sdk_cli_processes
from tests._helpers.https_server import enable_https
from tests._helpers.operator_agents import operator_agent_store
from tests._helpers.profile_auth import create_profile_auth_runtime
from tests._helpers.server_runner import ServerRunner, server_runner
from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Exercise the Linux bubblewrap path used by repro/resolve agents",
)

_REFRESH_INTERVAL_SECONDS = 0.1


@dataclass(frozen=True)
class CredentialRunner:
    client: httpx.Client
    stack: ServerRunner
    model_endpoint: str
    environment: dict[str, str]
    provider_requests: list[dict[str, str | None]]
    profile_tokens: tuple[str, ...] = ()


@pytest.fixture
def credential_source(tmp_path: Path) -> tuple[Path, tuple[str, str]]:
    secrets = (
        f"initial-test-secret-{uuid.uuid4().hex}",
        f"replacement-test-secret-{uuid.uuid4().hex}",
    )
    source = tmp_path / "credential.txt"
    source.write_text(secrets[0])
    return source, secrets


@pytest.fixture
def credential_upstream(
    credential_source: tuple[Path, tuple[str, str]],
) -> Iterator[tuple[str, list[str | None]]]:
    """Rotate the parent-side secret before allowing the second sandbox request."""
    captured: list[str | None] = []
    source, secrets = credential_source

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured.append(self.headers.get("Authorization"))
            if len(captured) == 1:
                source.write_text(secrets[1])
                time.sleep(_REFRESH_INTERVAL_SECONDS)
            body = b"authenticated-probe-reached-upstream"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/probe", captured
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.fixture
def credential_runner(
    tmp_path: Path,
    mock_llm_server_url: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[CredentialRunner]:
    """Give the real runner a verified TLS model upstream and private CA state."""
    if shutil.which("claude") is None:
        from omnigent.inner.claude_sdk_executor import _find_bundled_claude

        bundled_cli = _find_bundled_claude()
        assert bundled_cli is not None, "The real SDK fixture needs an installed Claude CLI"
        monkeypatch.setenv("PATH", f"{Path(bundled_cli).parent}{os.pathsep}{os.environ['PATH']}")
    profile_mode = getattr(request, "param", None) == "profile-pricing"
    provider_requests: list[dict[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            content = self.rfile.read(int(self.headers["Content-Length"]))
            provider_requests.append(
                {
                    "model": json.loads(content).get("model"),
                    "authorization": self.headers.get("Authorization"),
                    "path": self.path,
                }
            )
            path = self.path.removeprefix("/ai-gateway/anthropic") if profile_mode else self.path
            response = httpx.post(
                f"{mock_llm_server_url}{path}",
                content=content,
                headers={"Content-Type": "application/json"},
                timeout=30,
                trust_env=False,
            )
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers["Content-Type"])
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, format: str, *args: object) -> None:
            pass

    environment: dict[str, str] = {}
    profile_tokens: tuple[str, ...] = ()
    executable: Path | None = None
    profile_config: Path | None = None
    server_bootstrap = None
    if getattr(request, "param", None) in {"pricing", "profile-pricing"}:
        config_home = tmp_path / "pricing-config"
        config_home.mkdir()
        providers = {}
        for name, rates in (("cheap-default", (1, 2)), ("selected-provider", (7, 11))):
            providers[name] = {
                "kind": "key",
                **({"default": ["anthropic"]} if name == "cheap-default" else {}),
                "anthropic": {
                    "base_url": "https://localhost",
                    "api_key": "mock-key",
                    "pricing": {
                        "input_per_million": rates[0],
                        "output_per_million": rates[1],
                        "cache_read_per_million": 1,
                        "cache_write_per_million": 3,
                    },
                },
            }
        if profile_mode:
            profile_tokens = tuple(f"fixture-profile-{uuid.uuid4().hex}" for _ in range(2))
            profiles = tmp_path / "selected-profiles.ini"
            profiles.write_text(
                "".join(
                    f"[profile-{name}]\nhost = https://localhost\ntoken = {token}\n"
                    for name, token in zip(("a", "b"), profile_tokens, strict=True)
                )
            )
            profiles.chmod(0o600)
            providers["selected-provider"] = {"kind": "databricks", "profile": "profile-a"}
            _, _, executable = create_profile_auth_runtime(
                tmp_path / "profile-runtime",
                source="""
import configparser, os, sys
assert len(sys.argv) == 7
assert sys.argv[1:3] == ['auth-token', '--host']
assert sys.argv[4] == '--profile' and sys.argv[6] == '--force-refresh'
config = configparser.ConfigParser()
assert config.read(os.environ['DATABRICKS_CONFIG_FILE'])
profile = config[sys.argv[5]]
assert profile['host'] == sys.argv[3] == 'https://localhost'
assert 'PYTHONPATH' not in os.environ and 'ANTHROPIC_AUTH_TOKEN' not in os.environ
print(profile['token'])
""",
            )
            profile_config = profiles
            # The named mock model deliberately has no public catalog entry.
            server_bootstrap = """
import faulthandler
faulthandler.dump_traceback_later(60, repeat=True)
import omnigent.server.app as server_app
original_create_app = server_app.create_app
def fixture_app(*args, **kwargs):
    app = original_create_app(*args, **kwargs)
    from omnigent.llms import context_window
    original_find = context_window.find_catalog_models
    def fixture_catalog(model):
        return [] if model.startswith('mock-profile-pricing-') else original_find(model)
    context_window.find_catalog_models = fixture_catalog
    return app
server_app.create_app = fixture_app
from omnigent.cli import main
main()
"""
        config = {"providers": providers}
        if profile_mode:
            config["routing"] = {"provider": "none"}
        (config_home / "config.yaml").write_text(yaml.safe_dump(config))
        environment.update(
            {
                "OMNIGENT_CONFIG_HOME": str(config_home),
                "OMNIGENT_LAUNCH_PRICING_CONTEXTS": "1",
            }
        )
    with server_runner(
        tmp_path / "stack",
        workspace=tmp_path / "workspace",
        server_env=environment,
        server_bootstrap=server_bootstrap,
    ) as stack:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        enable_https(server, stack.runner_home / ".cache/omnigent-egress")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            # Translate only the fake provider's dial port; TLS and L7 checks stay active.
            shim = tmp_path / "provider-shim"
            shim.mkdir()
            (shim / "sitecustomize.py").write_text(f"""
from omnigent.inner.claude_model_access import _ClaudeRelay
original_init = _ClaudeRelay.__init__
def local_provider(self, **kwargs):
    original_init(self, **kwargs)
    self._provider_port = {server.server_port}
_ClaudeRelay.__init__ = local_provider
""")
            if executable is not None:
                with (shim / "sitecustomize.py").open("a") as source:
                    source.write(f"""
from pathlib import Path
from omnigent.inner import claude_model_access
from omnigent.inner.model_auth import _TrustedExecutable
helper = Path({str(executable)!r})
info = helper.stat()
pinned_helper = _TrustedExecutable(helper, (info.st_dev, info.st_ino))
claude_model_access._resolve_auth_executable = lambda: pinned_helper
""")
            runner_environment = {**environment, "PYTHONPATH": str(shim)}
            if profile_config is not None:
                runner_environment["DATABRICKS_CONFIG_FILE"] = str(profile_config)
            stack.start_runner(env=runner_environment)
            with (
                operator_agent_store(stack.base_url, stack.database_uri, stack.artifact_location),
                httpx.Client(
                    base_url=stack.base_url,
                    timeout=30,
                    trust_env=False,
                    headers={"x-omnigent-background-session-titles": "off"},
                ) as client,
            ):
                yield CredentialRunner(
                    client,
                    stack,
                    "https://localhost",
                    runner_environment,
                    provider_requests,
                    profile_tokens,
                )
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)


@pytest.mark.timeout(300)
def test_claude_sdk_credential_proxy_survives_transport_and_renews(
    credential_runner: CredentialRunner,
    mock_llm_server_url: str,
    credential_upstream: tuple[str, list[str | None]],
    credential_source: tuple[Path, tuple[str, str]],
    tmp_path: Path,
) -> None:
    """Refresh credentials within one real SDK shell call without exposing the source."""
    assert shutil.which("claude"), "Install the Claude CLI to exercise the real SDK harness"
    assert shutil.which("curl"), "Install curl to exercise the sandbox's outbound request"
    assert shutil.which("bwrap"), "Install bubblewrap to exercise the Linux sandbox"
    http_client = credential_runner.client
    live_runner_id = credential_runner.stack.runner_id
    model_endpoint = credential_runner.model_endpoint

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    source, secrets = credential_source
    upstream_url, captured = credential_upstream
    model = f"mock-credential-proxy-{uuid.uuid4().hex}"
    prompt = f"Run the credential probe {model}."
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": '{"title":"Credential proxy E2E"}'}],
        key=f"{model}-title",
        match=f"<session>\n{prompt}\n</session>",
    )
    agent_name = register_inline_agent(
        http_client,
        name=model,
        harness="claude-sdk",
        model=model,
        profile="",
        prompt="Execute the requested shell probe, then report completion.",
        mock_llm_base_url=model_endpoint,
        extra_config={
            "os_env": {
                "type": "caller_process",
                "cwd": str(workspace),
                "sandbox": {
                    "type": "linux_bwrap",
                    "read_paths": [str(Path(__file__).resolve().parents[2]), sys.prefix],
                    "write_paths": ["."],
                    "egress_rules": ["* localhost/**", "* 127.0.0.1/**"],
                    "egress_allow_private_destinations": True,
                    "credential_proxy": [
                        {
                            "type": "https_bearer",
                            "target": "127.0.0.1",
                            "env": "CREDENTIAL_TEST_TOKEN",
                            "source": {
                                "file": str(source),
                                "refresh_interval_seconds": _REFRESH_INTERVAL_SECONDS,
                            },
                        }
                    ],
                },
            }
        },
        operator_authored=True,
    )
    session_id = create_runner_bound_session(
        http_client, agent_name=agent_name, runner_id=live_runner_id
    )
    placeholder_file = workspace / "placeholder.txt"
    result_files = [workspace / f"result-{index}.txt" for index in range(2)]
    commands = [
        "set -eu",
        f"if cat {shlex.quote(str(source))} >/dev/null 2>&1; then exit 41; fi",
        f'printf "%s" "$CREDENTIAL_TEST_TOKEN" > {shlex.quote(str(placeholder_file))}',
    ]
    commands.extend(
        'curl --fail --silent --show-error --max-time 15 --noproxy "" '
        '--proxy "$HTTP_PROXY" --header "Authorization: Bearer $CREDENTIAL_TEST_TOKEN" '
        f"{shlex.quote(upstream_url)} > {shlex.quote(str(result_file))}"
        for result_file in result_files
    )
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_{uuid.uuid4().hex}",
                        "name": "mcp__omnigent__sys_os_shell",
                        "arguments": json.dumps({"command": "\n".join(commands)}),
                    }
                ]
            },
            {"text": "Credential probe completed."},
        ],
        key=model,
    )
    response_id = send_user_message_to_session(http_client, session_id=session_id, content=prompt)
    body = poll_session_until_terminal(
        http_client, session_id=session_id, response_id=response_id, timeout=240
    )
    assert body["status"] == "completed", body
    for result_file in result_files:
        assert result_file.is_file(), body
        assert result_file.read_text() == "authenticated-probe-reached-upstream", body
    assert captured == [f"Bearer {secret}" for secret in secrets]
    assert placeholder_file.read_text().startswith("oa_cred_")
    requests = httpx.get(f"{mock_llm_server_url}/mock/requests", params={"key": model})
    requests.raise_for_status()
    for secret in secrets:
        assert secret not in json.dumps(body)
        assert secret not in requests.text


def _read_accounted_usage(store, session_id: str, previous_usage: dict):
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    with store._session("test_connected_sdk_pricing_acceptance") as database:
        row = database.execute(
            select(
                SqlConversationMetadata.launch_pricing_context_id,
                SqlConversationMetadata.session_usage,
            ).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == session_id,
            )
        ).one()
    context_id, usage = row[0], json.loads(row[1]) if row[1] else {}
    return (
        (context_id, usage)
        if context_id and usage.get("input_tokens", 0) > previous_usage.get("input_tokens", 0)
        else None
    )


def _create_pricing_session(client: httpx.Client, stack: ServerRunner, *, model: str) -> str:
    from tests._helpers.operator_agents import post_operator_session
    from tests._helpers.session import bundle_files

    spec = {
        "spec_version": 1,
        "name": model,
        "instructions": "Reply with the requested marker.",
        "executor": {
            "type": "omnigent",
            "model": model,
            "auth": {"type": "provider", "name": "selected-provider"},
            "config": {"harness": "claude-sdk"},
        },
        "os_env": {
            "type": "caller_process",
            "cwd": str(stack.workspace),
            "sandbox": {
                "type": "linux_bwrap",
                "read_paths": [str(Path(__file__).resolve().parents[2]), sys.prefix],
                "write_paths": ["."],
                "egress_allow_private_destinations": True,
            },
        },
    }
    created = post_operator_session(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
    )
    assert created.status_code == 201, created.text
    return create_runner_bound_session(client, agent_name=model, runner_id=stack.runner_id)


@pytest.mark.timeout(420)
@pytest.mark.parametrize("credential_runner", ["pricing"], indirect=True)
def test_connected_sdk_prices_survive_reuse_and_refresh_after_runner_restart(
    credential_runner: CredentialRunner,
    mock_llm_server_url: str,
) -> None:
    from omnigent.server.launch_pricing import LaunchPricingService
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.live_server import terminate_process
    from tests._helpers.polling import poll_until
    from tests.e2e.conftest import get_mock_message_requests

    assert shutil.which("bwrap"), "The brokered SDK acceptance needs bubblewrap"
    client, stack = credential_runner.client, credential_runner.stack
    model = f"mock-connected-pricing-{uuid.uuid4().hex}"
    markers = [f"PRICING_RECEIPT_TURN_{index}" for index in range(4)]
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "text": marker,
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 10,
                },
            }
            for marker in markers
        ],
        key=model,
    )
    session_id = _create_pricing_session(client, stack, model=model)
    store = SqlAlchemyConversationStore(stack.database_uri)
    service = LaunchPricingService(
        store.launch_pricing, LocalArtifactStore(str(stack.artifact_location))
    )
    identities = []
    contexts = []
    previous_usage = {}
    original_cli: dict[int, psutil.Process] = {}
    worker: psutil.Process | None = None

    def read_accounted_usage():
        return _read_accounted_usage(store, session_id, previous_usage)

    try:
        for index, marker in enumerate(markers):
            if index == 1:
                config_file = (
                    Path(credential_runner.environment["OMNIGENT_CONFIG_HOME"]) / "config.yaml"
                )
                config = yaml.safe_load(config_file.read_text())
                config["providers"]["selected-provider"]["anthropic"]["pricing"] = {
                    "input_per_million": 70,
                    "output_per_million": 110,
                    "cache_read_per_million": 10,
                    "cache_write_per_million": 30,
                }
                config_file.write_text(yaml.safe_dump(config))
                stack.restart_server()
            elif index == 2:
                assert stack.runner is not None
                original_cli = claude_sdk_cli_processes(stack.runner.pid, model=model)
                assert original_cli, "The completed SDK turn must retain its CLI"
                roots = [
                    process
                    for process in original_cli.values()
                    if process.ppid() not in original_cli
                ]
                assert len(roots) == 1, f"Ambiguous CLI launches: {sorted(original_cli)}"
                workers = []
                for parent in roots[0].parents():
                    arguments = parent.cmdline()
                    if (
                        "--conversation-id" in arguments
                        and arguments[arguments.index("--conversation-id") + 1] == session_id
                    ):
                        workers.append(parent)
                assert len(workers) == 1, "The CLI must have one owning session worker"
                worker = workers[0]
                for process in original_cli.values():
                    with suppress(psutil.NoSuchProcess):
                        process.terminate()
                _, alive = psutil.wait_procs(list(original_cli.values()), timeout=20)
                for process in alive:
                    process.kill()
                _, alive = psutil.wait_procs(alive, timeout=10)
                assert not alive and worker.is_running()
            elif index == 3:
                terminate_process(stack.runner)
                poll_until(
                    lambda: (
                        not client.get(f"/v1/runners/{stack.runner_id}/status")
                        .json()
                        .get("online")
                    ),
                    timeout_s=60,
                )
                stack.runner = None
                stack.start_runner(env=credential_runner.environment)
            response_id = send_user_message_to_session(
                client, session_id=session_id, content=f"Reply with {marker}"
            )
            result = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=120
            )
            assert result["status"] == "completed", f"{result}\n{stack.log_tail()}"
            assert marker in json.dumps(result["output"]), result
            poll_until(read_accounted_usage, timeout_s=15)
            accounted = read_accounted_usage()
            assert accounted is not None
            context_id, usage = accounted
            contexts.append(context_id)
            record = store.launch_pricing.get(session_id, context_id)
            assert record is not None
            identity = service.read_identity(record)
            identities.append(identity)
            assert identity.provider_name == "selected-provider" and identity.rates is not None
            multiplier = 1 if index < 3 else 10
            assert identity.rates.input_per_million == 7 * multiplier
            rates = {
                "input_tokens": 7,
                "output_tokens": 11,
                "cache_read_input_tokens": 1,
                "cache_creation_input_tokens": 3,
            }
            expected = (
                sum(
                    (usage.get(key, 0) - previous_usage.get(key, 0)) * rate * multiplier
                    for key, rate in rates.items()
                )
                / 1_000_000
            )
            billed = usage.get("total_cost_usd", 0) - previous_usage.get("total_cost_usd", 0)
            assert billed == pytest.approx(expected), {
                "usage": usage,
                "previous": previous_usage,
                "identity": identity,
            }
            assert usage.get("input_tokens", 0) > previous_usage.get("input_tokens", 0)
            assert "runtime_pricing" not in json.dumps(result)
            if index == 2:
                assert stack.runner is not None and worker is not None and worker.is_running()
                replacement_cli = claude_sdk_cli_processes(stack.runner.pid, model=model)
                assert replacement_cli and replacement_cli.keys().isdisjoint(original_cli)
                assert all(worker in process.parents() for process in replacement_cli.values())
            previous_usage = usage
        assert contexts[0] == contexts[1] and contexts[2] != contexts[0]
        assert contexts[3] not in contexts[:3]
        original = store.launch_pricing.get(session_id, contexts[0])
        assert original is not None and service.read_identity(original) == identities[0]
        requests = get_mock_message_requests(mock_llm_server_url, key=model)
        assert len(requests) >= 4

        assert stack.runner is not None
        before_failure_cli = claude_sdk_cli_processes(stack.runner.pid, model=model)
        assert before_failure_cli
        roots = [
            process
            for process in before_failure_cli.values()
            if process.ppid() not in before_failure_cli
        ]
        assert len(roots) == 1
        workers = []
        for parent in roots[0].parents():
            arguments = parent.cmdline()
            if (
                "--conversation-id" in arguments
                and arguments[arguments.index("--conversation-id") + 1] == session_id
            ):
                workers.append(parent)
        assert len(workers) == 1
        surviving_worker = workers[0]
        before_failure = store.launch_pricing.get(session_id, contexts[-1])
        assert before_failure is not None
        failure_marker = f"fixture-provider-stop-{uuid.uuid4().hex}"
        configure_mock_llm(
            mock_llm_server_url, [{"error": failure_marker, "status_code": 400}], key=model
        )
        failed_id = send_user_message_to_session(
            client, session_id=session_id, content="Exercise the provider error."
        )
        failed = poll_session_until_terminal(
            client, session_id=session_id, response_id=failed_id, timeout=120
        )
        assert failed["status"] == "failed" and failure_marker in json.dumps(failed), failed
        poll_until(
            lambda: not claude_sdk_cli_processes(stack.runner.pid, model=model),
            timeout_s=60,
        )
        assert surviving_worker.is_running()
        assert _read_accounted_usage(store, session_id, {}) == (contexts[-1], previous_usage)
        assert service.read_identity(before_failure) == identities[-1]

        recovered_marker = "PRICING_AFTER_PROVIDER_FAILURE"
        configure_mock_llm(
            mock_llm_server_url,
            [
                {
                    "text": recovered_marker,
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 10,
                    },
                }
            ],
            key=model,
        )
        recovered_id = send_user_message_to_session(
            client, session_id=session_id, content=f"Reply with {recovered_marker}"
        )
        recovered = poll_session_until_terminal(
            client, session_id=session_id, response_id=recovered_id, timeout=120
        )
        assert recovered["status"] == "completed", recovered
        assert recovered_marker in json.dumps(recovered["output"])
        poll_until(read_accounted_usage, timeout_s=15)
        accounted = read_accounted_usage()
        assert accounted is not None
        recovered_context, recovered_usage = accounted
        assert recovered_context not in contexts
        recovered_record = store.launch_pricing.get(session_id, recovered_context)
        assert recovered_record is not None
        assert recovered_record.sequence == before_failure.sequence + 1
        assert service.read_identity(recovered_record) == identities[-1]
        recovery_rates = {
            "input_tokens": 70,
            "output_tokens": 110,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 30,
        }
        expected = (
            sum(
                (recovered_usage.get(key, 0) - previous_usage.get(key, 0)) * rate
                for key, rate in recovery_rates.items()
            )
            / 1_000_000
        )
        assert recovered_usage["total_cost_usd"] - previous_usage[
            "total_cost_usd"
        ] == pytest.approx(expected)
        assert surviving_worker.is_running()
        recovered_cli = claude_sdk_cli_processes(stack.runner.pid, model=model)
        assert recovered_cli and recovered_cli.keys().isdisjoint(before_failure_cli)
        assert all(surviving_worker in process.parents() for process in recovered_cli.values())
        assert "runtime_pricing" not in json.dumps(recovered)
        original = store.launch_pricing.get(session_id, contexts[0])
        assert original is not None and service.read_identity(original) == identities[0]
    except Exception as exc:
        raise AssertionError(f"{exc}\n{stack.log_tail()}") from exc
    finally:
        client.delete(f"/v1/sessions/{session_id}")


@pytest.mark.timeout(360)
@pytest.mark.parametrize("credential_runner", ["profile-pricing"], indirect=True)
def test_connected_profile_sdk_retains_source_and_unknown_prices_across_restarts(
    credential_runner: CredentialRunner,
    mock_llm_server_url: str,
) -> None:
    """Bind real helper credentials to SDK receipts without inventing missing prices."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlLaunchPricingContext, current_workspace_id
    from omnigent.server.launch_pricing import LaunchPricingService
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.live_server import terminate_process
    from tests._helpers.polling import poll_until

    assert shutil.which("bwrap"), "The brokered SDK acceptance needs bubblewrap"
    client, stack = credential_runner.client, credential_runner.stack
    model = f"mock-profile-pricing-{uuid.uuid4().hex}"
    markers = [f"PROFILE_RECEIPT_TURN_{index}" for index in range(3)]
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "text": marker,
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 10,
                },
            }
            for marker in markers
        ],
        key=model,
    )
    session_id = _create_pricing_session(client, stack, model=model)
    store = SqlAlchemyConversationStore(stack.database_uri)
    service = LaunchPricingService(
        store.launch_pricing, LocalArtifactStore(str(stack.artifact_location))
    )
    config_file = Path(credential_runner.environment["OMNIGENT_CONFIG_HOME"]) / "config.yaml"
    contexts, identities = [], []
    previous_usage = {}
    original_cli: dict[int, psutil.Process] = {}
    old_checkpoint = None

    def read_accounted_usage():
        return _read_accounted_usage(store, session_id, previous_usage)

    def read_original_checkpoint():
        with store._session("test_profile_sdk_original_checkpoint") as database:
            return database.execute(
                select(SqlLaunchPricingContext.checkpoint).where(
                    SqlLaunchPricingContext.workspace_id == current_workspace_id(),
                    SqlLaunchPricingContext.conversation_id == session_id,
                    SqlLaunchPricingContext.id == contexts[0],
                )
            ).scalar_one()

    try:
        for index, marker in enumerate(markers):
            if index == 1:
                config = yaml.safe_load(config_file.read_text())
                config["providers"]["cheap-default"]["anthropic"]["pricing"] = {
                    "input_per_million": 1000,
                    "output_per_million": 2000,
                }
                config_file.write_text(yaml.safe_dump(config))
                stack.restart_server()
            elif index == 2:
                config = yaml.safe_load(config_file.read_text())
                config["providers"]["selected-provider"]["profile"] = "profile-b"
                config_file.write_text(yaml.safe_dump(config))
                terminate_process(stack.runner)
                poll_until(
                    lambda: (
                        not client.get(f"/v1/runners/{stack.runner_id}/status")
                        .json()
                        .get("online")
                    ),
                    timeout_s=60,
                )
                stack.runner = None
                stack.start_runner(env=credential_runner.environment)
            captured_before = len(credential_runner.provider_requests)
            response_id = send_user_message_to_session(
                client, session_id=session_id, content=f"Reply with {marker}"
            )
            result = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=120
            )
            assert result["status"] == "completed", f"{result}\n{stack.log_tail()}"
            assert marker in json.dumps(result["output"]), result
            poll_until(read_accounted_usage, timeout_s=15)
            accounted = read_accounted_usage()
            assert accounted is not None
            context_id, usage = accounted
            contexts.append(context_id)
            record = store.launch_pricing.get(session_id, context_id)
            assert record is not None
            identity = service.read_identity(record)
            identities.append(identity)
            assert (
                identity.harness == "claude-sdk" and identity.provider_name == "selected-provider"
            )
            assert identity.rates is None
            assert usage["input_tokens"] == 100 * (index + 1)
            assert usage["output_tokens"] == 5 * (index + 1)
            assert usage["cache_read_input_tokens"] == 20 * (index + 1)
            assert usage["cache_creation_input_tokens"] == 10 * (index + 1)
            # Neither the SDK adapter nor this absent catalog supplies a dollar amount.
            assert "total_cost_usd" not in usage and "reported_cost_usd" not in usage
            assert "total_cost_usd" not in usage["by_model"][model]
            assert "reported_cost_usd" not in usage["by_model"][model]
            captured = [
                row
                for row in credential_runner.provider_requests[captured_before:]
                if row["model"] == model
            ]
            expected_token = credential_runner.profile_tokens[0 if index < 2 else 1]
            assert captured and all(
                row["authorization"] == f"Bearer {expected_token}"
                and row["path"].startswith("/ai-gateway/anthropic/v1/messages")
                for row in captured
            ), captured
            serialized = json.dumps(result)
            assert "runtime_pricing" not in serialized
            assert not any(token in serialized for token in credential_runner.profile_tokens)
            assert stack.runner is not None
            current_cli = claude_sdk_cli_processes(stack.runner.pid, model=model)
            assert current_cli
            if index == 0:
                original_cli = current_cli
            elif index == 1:
                assert current_cli.keys() == original_cli.keys()
                assert all(current_cli[pid] == process for pid, process in original_cli.items())
                old_checkpoint = read_original_checkpoint()
            else:
                assert current_cli.keys().isdisjoint(original_cli)
                assert read_original_checkpoint() == old_checkpoint
            previous_usage = usage
        assert contexts[0] == contexts[1] and contexts[2] != contexts[0]
        original = store.launch_pricing.get(session_id, contexts[0])
        assert original is not None and service.read_identity(original) == identities[0]
    except Exception as exc:
        raise AssertionError(f"{exc}\n{stack.log_tail()}") from exc
    finally:
        client.delete(f"/v1/sessions/{session_id}")
