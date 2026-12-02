"""Real Codex requests authenticate to the endpoint declared by inline auth."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import threading
import tomllib
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexNativeAppServer,
    _codex_provider_launch,
    preload_codex_thread_for_resume,
    resolve_native_codex_launch,
)
from omnigent.inner.codex_harness import _build_codex_executor
from omnigent.inner.executor import ExecutorError, TurnComplete
from omnigent.onboarding.provider_config import FamilyConfig, ModelPricingConfig, ProviderEntry
from omnigent.runner.launch_pricing import RunnerLaunchPricing
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.runtime.workflow import _build_codex_spawn_env
from omnigent.spec.types import AgentSpec, ApiKeyAuth, ExecutorSpec
from tests.e2e._codex_loopback_resume import clean_codex_env
from tests.e2e._harness_probes import cli_unavailable_reason
from tests.e2e.test_codex_gateway_stale_bearer_e2e import FRESH_TOKEN, _FakeGateway


@pytest.mark.posix_only
@pytest.mark.timeout(90)
@pytest.mark.parametrize("harness", ["codex", "codex-native"])
async def test_inline_auth_reaches_endpoint_with_expected_bearer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """Both launch paths complete a turn using only the spec's key and endpoint."""
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")
    codex_path = shutil.which("codex")
    assert codex_path is not None

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    gateway = _FakeGateway()
    thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "config.yaml").write_text(
            json.dumps(
                {
                    "providers": {
                        "other": {
                            "kind": "key",
                            "default": True,
                            "openai": {
                                "base_url": f"{gateway.host}/other",
                                "api_key": "wrong-provider-key",
                            },
                        }
                    }
                }
            )
        )
        spec = AgentSpec(
            spec_version=1,
            name="inline-auth-probe",
            instructions="Say hello.",
            skills_filter="none",
            executor=ExecutorSpec(
                type="omnigent",
                config={"harness": harness},
                model="mock-model",
                auth=ApiKeyAuth(api_key=FRESH_TOKEN, base_url=f"{gateway.host}/v1"),
            ),
        )
        if harness == "codex":
            env = _build_codex_spawn_env(spec, cwd=tmp_path)
            # Never let a regression send this probe to a real provider.
            assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{gateway.host}/v1"
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", "false")
            executor = _build_codex_executor()
            try:
                events = [
                    event
                    async for event in executor.run_turn(
                        [{"role": "user", "content": "hello?", "session_id": "inline-auth"}],
                        [],
                        spec.instructions,
                    )
                ]
            finally:
                await executor.close()
            assert not [event for event in events if isinstance(event, ExecutorError)]
            completions = [event for event in events if isinstance(event, TurnComplete)]
            assert len(completions) == 1
            assert completions[0].response == "gateway says hello"
        else:
            launch = resolve_native_codex_launch(model=spec.executor.model, spec=spec)
            config = tomllib.loads("\n".join(launch.config_overrides))
            provider = config["model_providers"][config["model_provider"]]
            assert provider["base_url"] == f"{gateway.host}/v1"
            args = [codex_path, "exec", "--skip-git-repo-check", "--ephemeral", "--json"]
            for override in launch.config_overrides:
                args.extend(["-c", override])
            args.append("Say hello.")
            result = await asyncio.to_thread(
                subprocess.run,
                args,
                cwd=tmp_path,
                env={
                    "PATH": os.environ["PATH"],
                    "CODEX_HOME": str(codex_home),
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                capture_output=True,
                text=True,
                timeout=45,
            )
            assert result.returncode == 0, result.stderr
            assert "gateway says hello" in result.stdout

        assert gateway.auth_headers_seen
        assert set(gateway.auth_headers_seen) == {f"Bearer {FRESH_TOKEN}"}
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(timeout=5)


@pytest.mark.posix_only
@pytest.mark.timeout(180)
async def test_native_static_provider_candidate_matches_the_actual_owned_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property,
) -> None:
    """Real native turns retain original rates through HTTP publication and ledger storage."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.harnesses.codex_native.pricing import NativeCodexUsageEvent
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.operator_agents import operator_agent_store, post_operator_session
    from tests._helpers.server_runner import server_runner
    from tests._helpers.session import bundle_files

    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")
    codex_path = shutil.which("codex")
    assert codex_path is not None
    source_home = tmp_path / "source-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    child_home = tmp_path / "child-home"
    child_home.mkdir()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    gateway = _FakeGateway()
    gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    provider = ProviderEntry(
        name="selected-native-provider",
        kind="key",
        families={
            "openai": FamilyConfig(
                base_url=gateway.host + "/v1",
                api_key=FRESH_TOKEN,
                pricing=ModelPricingConfig(input_per_million=7, output_per_million=11),
            )
        },
    )
    thread_id: str | None = None
    original_identity = None
    observations = []
    publications = []
    contexts = {}
    sources = {}
    received_frames = {}

    async def acknowledge(response: httpx.Response) -> None:
        request = response.request
        if not request.url.path.endswith("/launch-pricing"):
            return
        assert request.url.path == f"/v1/sessions/{session_id}/launch-pricing"
        await response.aread()
        assert response.status_code == 200, response.text
        report = json.loads(request.content)
        publications.append(report)
        contexts.setdefault(report["invocation_id"], response.json()["context_id"])

    resources = contextlib.ExitStack()
    accounting_client = None
    try:
        stack = resources.enter_context(
            server_runner(
                tmp_path / "accounting",
                workspace=workspace,
                server_env={
                    "OMNIGENT_LAUNCH_PRICING_CONTEXTS": "1",
                    "OPENAI_API_KEY": "fixture-key",
                    "OPENAI_BASE_URL": gateway.host + "/v1",
                    "DATABRICKS_CONFIG_PROFILE": None,
                },
            )
        )
        resources.enter_context(
            operator_agent_store(
                stack.base_url,
                stack.database_uri,
                stack.artifact_location,
            )
        )
        setup_client = resources.enter_context(
            httpx.Client(base_url=stack.base_url, trust_env=False)
        )
        created = post_operator_session(
            setup_client.post,
            "/v1/sessions",
            bundle_files(
                {
                    "config.yaml": json.dumps(
                        {
                            "spec_version": 1,
                            "name": "native-pricing-" + uuid4().hex,
                            "instructions": "Reply with the requested marker.",
                            "executor": {
                                "type": "omnigent",
                                "config": {"harness": "codex-native"},
                            },
                        }
                    ).encode(),
                }
            ),
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["session_id"]
        store = SqlAlchemyConversationStore(stack.database_uri)
        assert store.set_runner_id(session_id, stack.runner_id)
        ledger = store.launch_pricing
        assert ledger is not None
        admission_id = ledger.begin_admission(session_id, stack.runner_id)
        accounting_client = httpx.AsyncClient(
            base_url=stack.base_url,
            event_hooks={"response": [acknowledge]},
            trust_env=False,
        )
        pricing = RunnerLaunchPricing(accounting_client)
        pricing.bind_admission(session_id, admission_id)
        process_order = HarnessProcessManager(tmp_parent=tmp_path / "process-order")
        for phase, expected_input_rate, expected_output_rate in (
            ("fresh", 7, 11),
            ("resumed", 70, 110),
        ):
            launch = _codex_provider_launch(provider, "mock-model")
            assert launch is not None and launch.pricing_candidate is not None
            app_server = CodexNativeAppServer(
                codex_path=codex_path,
                socket_path=bridge_dir / "app-server.sock",
                codex_home=tmp_path / "native-home",
                env=clean_codex_env(child_home),
                config_overrides=[
                    *launch.config_overrides,
                    "analytics.enabled=false",
                    "feedback.enabled=false",
                    "features.plugins=false",
                    'otel.metrics_exporter="none"',
                    "check_for_update_on_startup=false",
                ],
                cwd=workspace,
                bridge_dir=bridge_dir,
                pinned_model="mock-model",
                pricing_candidate=launch.pricing_candidate,
                reconcile_process_registry=False,
            )
            client: CodexAppServerClient | None = None
            try:
                await app_server.start()
                assert app_server.codex_cli_version is not None
                if app_server.codex_cli_version < (0, 166, 0):
                    pytest.skip(
                        "native provider confirmation needs Codex 0.166; "
                        "older clients retain legacy accounting"
                    )
                assert app_server.codex_cli_version >= (0, 166, 0)
                owner = app_server.pricing_owner
                if owner is None:
                    client = CodexAppServerClient(
                        app_server.socket_path, client_name="native-pricing-shape"
                    )
                    await client.connect()

                    def shape(value):
                        if isinstance(value, dict):
                            return {key: shape(item) for key, item in value.items()}
                        if isinstance(value, list):
                            return [shape(item) for item in value]
                        if value is None or type(value) in (bool, int, float):
                            return value
                        return f"<{type(value).__name__}>"

                    reads = []
                    for include_layers in (False, True):
                        raw = await client.request(
                            "config/read",
                            {"includeLayers": include_layers, "cwd": str(workspace)},
                        )
                        effective = raw.get("result", {}).get("config", {})
                        reads.append(
                            {
                                "include_layers": include_layers,
                                "shape": shape(raw),
                                "provider_matches": effective.get("model_provider")
                                == launch.pricing_candidate.provider_id,
                                "definition_matches": launch.pricing_candidate.matching_config(
                                    effective
                                )
                                is not None,
                            }
                        )
                    record_property("native_startup_config_shape", json.dumps(reads))
                    record_property(
                        "native_expected_config_shape",
                        json.dumps(shape(tomllib.loads("\n".join(launch.config_overrides)))),
                    )
                assert owner is not None, "actual startup config did not match the selected source"
                pricing.prepare_native(
                    session_id, owner, reserve_sequence=process_order.reserve_pricing_sequence
                )
                client = CodexAppServerClient(
                    app_server.socket_path,
                    client_name="native-pricing",
                    pricing_owner=owner,
                )
                await client.connect()
                if thread_id is None:
                    response = await client.request(
                        "thread/start",
                        {
                            "model": "mock-model",
                            "cwd": str(workspace),
                            "approvalPolicy": "never",
                            "sandbox": "read-only",
                        },
                    )
                    thread_id = response["result"]["thread"]["id"]
                    owner.note_fresh_thread(thread_id)
                else:
                    await client.close()
                    client = await preload_codex_thread_for_resume(
                        str(app_server.socket_path),
                        thread_id,
                        cwd=workspace,
                        retain_client=True,
                        pricing_owner=owner,
                    )
                    assert client is not None
                    assert len(publications) == 2, "resume must publish before new model work"
                    response = await client.request(
                        "thread/resume", {"threadId": thread_id, "excludeTurns": True}
                    )
                binding = owner.confirm_thread(thread_id, response)
                assert binding is not None and binding.thread_id == thread_id
                assert binding.usage_baseline is not None
                assert binding.usage_baseline.as_report() == {
                    "input_tokens": 0 if phase == "fresh" else 2,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0 if phase == "fresh" else 2,
                    "cache_creation_input_tokens": 0,
                }
                assert binding.identity.provider_name == "selected-native-provider"
                assert binding.identity.rates is not None
                assert binding.identity.rates.input_per_million == expected_input_rate
                assert binding.identity.rates.output_per_million == expected_output_rate
                process_sequence = (1 if phase == "fresh" else 2) * 2**32
                context_id = await owner.publish_thread(binding)
                assert context_id is not None
                publication = publications[-1]
                assert publication == {
                    "admission_id": admission_id,
                    "invocation_id": binding.invocation_id,
                    "sequence": process_sequence + binding.sequence,
                    "identity": binding.identity.model_dump(mode="json"),
                    "baseline": binding.usage_baseline.as_report(),
                }
                if original_identity is None:
                    original_identity = binding.identity
                else:
                    assert binding.identity != original_identity
                # Later configuration changes belong to the next actual producer.
                provider.families["openai"] = replace(
                    provider.families["openai"],
                    pricing=ModelPricingConfig(input_per_million=70, output_per_million=110),
                )
                phase_usage = []
                sources[phase] = owner
                received_frames[phase] = []
                coalescer = forwarder._SessionUsageCoalescer(
                    accounting_client,
                    session_id,
                    model="mock-model",
                    pricing_owner=owner,
                )
                tracker = forwarder._CodexElicitationTaskTracker()
                for turn in range(2):
                    await client.request(
                        "turn/start",
                        {
                            "threadId": thread_id,
                            "input": [{"type": "text", "text": f"hello {phase} {turn}"}],
                        },
                    )
                    async with asyncio.timeout(30):
                        async for event in client.iter_events():
                            if event.get("method") == "thread/tokenUsage/updated":
                                assert event["params"]["threadId"] == thread_id
                                phase_usage.append(event["params"]["tokenUsage"])
                                assert isinstance(event, NativeCodexUsageEvent)
                                received_frames[phase].append(event)
                                await forwarder._handle_event(
                                    accounting_client,
                                    session_id=session_id,
                                    bridge_dir=bridge_dir,
                                    event=event,
                                    usage_coalescer=coalescer,
                                    elicitation_tracker=tracker,
                                    expected_thread_id=thread_id,
                                )
                            if event.get("method") in {"turn/completed", "turn/failed"}:
                                assert event["method"] == "turn/completed", event
                                assert event["params"]["turn"]["status"] == "completed", event
                                break
                        else:
                            pytest.fail("native event stream ended during the turn")
                    resumed = await client.request(
                        "thread/resume", {"threadId": thread_id, "excludeTurns": True}
                    )
                    assert owner.confirm_thread(thread_id, resumed) == binding
                    assert (
                        await pricing.context_for_native(
                            session_id, owner, binding, process_sequence=process_sequence
                        )
                        == context_id
                    )
                    assert await owner.publish_thread(binding) == context_id
                    assert original_identity.rates.input_per_million == 7
                assert phase_usage
                await tracker.close()
                accounted = store.get_conversation(session_id)
                assert accounted is not None and accounted.session_usage is not None
                expected_tokens = 2 if phase == "fresh" else 4
                expected_cost = 0.000036 if phase == "fresh" else 0.000396
                assert accounted.session_usage["input_tokens"] == expected_tokens
                assert accounted.session_usage["output_tokens"] == expected_tokens
                assert accounted.session_usage["total_cost_usd"] == pytest.approx(expected_cost)
                observations.append(
                    {
                        "phase": phase,
                        "version": app_server.codex_cli_version,
                        "provider": binding.identity.model_dump(mode="json"),
                        "raw_usage_baseline": binding.usage_baseline.as_report(),
                        "publication": publication,
                        "acknowledged_context_id": context_id,
                        "usage_frames": phase_usage,
                        "accounted_usage": dict(accounted.session_usage),
                    }
                )
            finally:
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                await app_server.close()
            assert owner.confirm_thread(thread_id, response) is None
            assert await owner.publish_thread(binding) is None
            assert (
                await pricing.context_for_native(
                    session_id, owner, binding, process_sequence=process_sequence
                )
                is None
            )
        assert original_identity.rates.input_per_million == 7
        assert gateway.auth_headers_seen
        assert set(gateway.auth_headers_seen) == {f"Bearer {FRESH_TOKEN}"}
        assert len(publications) == len(contexts) == 2
        original_frame = received_frames["fresh"][-1]
        late = forwarder._SessionUsageCoalescer(
            accounting_client,
            session_id,
            model="mock-model",
            pricing_owner=sources["fresh"],
        )
        late.record(original_frame["params"], pricing_frame=original_frame.pricing_frame)
        await late.flush()
        after_late = store.get_conversation(session_id)
        assert after_late is not None
        assert after_late.session_usage == observations[-1]["accounted_usage"]
        with store._session("test_native_pricing_current_context") as database:
            current = database.scalar(
                select(SqlConversationMetadata.launch_pricing_context_id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == session_id,
                )
            )
        assert current == observations[-1]["acknowledged_context_id"]
        record_property("native_provider_observations", json.dumps(observations))
        record_property("native_http_ledger_verified", "true")
    finally:
        try:
            if accounting_client is not None:
                await accounting_client.aclose()
        finally:
            try:
                resources.close()
            finally:
                gateway.shutdown()
                gateway.server_close()
                gateway_thread.join(timeout=5)
