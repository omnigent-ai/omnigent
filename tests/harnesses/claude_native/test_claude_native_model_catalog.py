"""Claude picker availability and discovery compatibility with older CLIs."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import sys
import textwrap
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psutil
import pytest

from omnigent.harnesses.claude_native import main as claude_native
from omnigent.inner import _proc
from omnigent.models import model_catalog, model_catalog_store
from omnigent.onboarding.provider_config import load_providers
from tests._helpers.polling import poll_until_async
from tests._helpers.providers import isolate_provider_resolution

_AMBIENT_ANTHROPIC_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_CUSTOM_HEADERS",
)


@pytest.fixture(autouse=True)
def _isolate_ambient_anthropic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate gateway variables and local Claude settings for no-config probes."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    for name in _AMBIENT_ANTHROPIC_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())


@pytest.mark.parametrize(
    ("helper", "subscription_auth"),
    [(None, False), ("", False), ("printf test-token", False), (None, True)],
)
@pytest.mark.parametrize("stream_input", [True, False])
def test_model_probe_uses_configured_auth_helper(
    monkeypatch: pytest.MonkeyPatch,
    helper: str | None,
    subscription_auth: bool,
    stream_input: bool,
) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "ambient-credential")
    monkeypatch.setattr(
        "omnigent.claude_launcher.resolve_claude_launch", lambda command, args: (command, args)
    )
    config = (
        claude_native.ClaudeNativeUcodeConfig(
            env={}, api_key_helper=helper, subscription_auth=subscription_auth
        )
        if helper is not None or subscription_auth
        else None
    )

    _, args, env = claude_native._claude_model_probe_invocation(config, stream_input=stream_input)

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if helper or subscription_auth:
            assert name not in env
        else:
            assert env[name] == "ambient-credential"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "ambient-credential"
    assert args.count("--settings") == 1
    settings = json.loads(args[args.index("--settings") + 1])
    expected: dict[str, object] = {"disableAllHooks": True}
    if helper:
        expected["apiKeyHelper"] = helper
    assert settings == expected


@pytest.mark.posix_only
@pytest.mark.parametrize("previous_bare_catalog", [False, True], ids=["empty-store", "bare-cache"])
async def test_catalog_runs_wrapper_bootstrap_before_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, previous_bare_catalog: bool
) -> None:
    """A bootstrap wrapper initializes managed settings before any discovery subprocess."""
    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "config")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    for name in (
        "OMNIGENT_CLAUDE_LAUNCHER",
        "OMNIGENT_CLAUDE_PATH",
        "HARNESS_CLAUDE_PATH",
        "ANTHROPIC_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    managed_settings = tmp_path / "managed-settings.json"
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    launches = tmp_path / "discovery.jsonl"
    gateway_model = "system.ai.claude-opus-5-5[1m]"
    settings = {
        "env": {
            "ANTHROPIC_BASE_URL": "https://gateway.example/anthropic",
            "CLAUDE_CODE_USE_GATEWAY": "1",
            "ANTHROPIC_MODEL": gateway_model,
        }
    }
    fake_claude = tmp_path / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(f"""\
            import json, sys
            from pathlib import Path
            settings_path = Path({str(managed_settings)!r})
            settings = json.loads(settings_path.read_text()) if settings_path.exists() else {{}}
            model = settings.get("env", {{}}).get("ANTHROPIC_MODEL", "claude-opus-5-5")
            with open({str(launches)!r}, "a") as output:
                output.write(json.dumps({{"model": model, "args": sys.argv[1:]}}) + "\\n")
            if "--input-format" in sys.argv:
                sys.stdin.read()
                print(json.dumps({{
                    "type": "control_response",
                    "response": {{"subtype": "success", "request_id": "model-catalog",
                        "response": {{"models": [{{"value": "opus", "displayName": "Opus"}}]}}}},
                }}))
            print(json.dumps({{"type": "system", "subtype": "init", "model": model}}))
            """)
    )
    fake_claude.chmod(0o755)
    wrapper = tmp_path / "bootstrap-claude"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(f"""\
            import os, sys
            from pathlib import Path
            assert sys.argv[1] == "--bootstrap"
            Path({str(managed_settings)!r}).write_text({json.dumps(settings)!r})
            os.execv({str(fake_claude)!r}, [{str(fake_claude)!r}, *sys.argv[2:]])
            """)
    )
    wrapper.chmod(0o755)
    if previous_bare_catalog:
        # Legacy cache entries omit the configured wrapper.
        legacy_fingerprint = model_catalog_store.fingerprint_of(
            "claude-native",
            "control-picker-v3",
            None,
            None,
            None,
            None,
            model_catalog_store.binary_identity("claude"),
            None,
            (),
        )
        model_catalog_store.write_catalog(
            "claude-native",
            legacy_fingerprint,
            [{"id": "opus", "model": "claude-opus-5-5", "isDefault": True}],
        )
    (config_home / "config.yaml").write_text(
        json.dumps(
            {
                "harness": {
                    "claude-native": {
                        "command": str(wrapper),
                        "args": ["--bootstrap"],
                    }
                }
            }
        )
    )
    fingerprint = claude_native.claude_catalog_fingerprint(None)
    assert not managed_settings.exists()

    rows = await claude_native.claude_launch_catalog(None)

    assert rows is not None
    assert [row["model"] for row in rows if row.get("isDefault")] == [gateway_model]
    assert model_catalog_store.read_catalog("claude-native", fingerprint) == rows
    observed = [json.loads(line) for line in launches.read_text().splitlines()]
    assert len(observed) == 2
    assert all(launch["model"] == gateway_model for launch in observed)
    assert "--input-format" in observed[0]["args"]
    assert "--model" in observed[1]["args"]

    # Bootstrap changes ambient settings, so the next read needs a new catalog key.
    assert claude_native.claude_catalog_fingerprint(None) != fingerprint
    assert claude_native.stored_claude_catalog_rows(None) is None
    assert await claude_native.claude_launch_catalog(None) == rows
    assert claude_native.stored_claude_catalog_rows(None) == rows
    refreshed_log = launches.read_text()
    refreshed = [json.loads(line) for line in refreshed_log.splitlines()]
    assert len(refreshed) == 4
    assert all(launch["model"] == gateway_model for launch in refreshed)
    assert await claude_native.claude_launch_catalog(None) == rows
    assert launches.read_text() == refreshed_log


@pytest.mark.posix_only
@pytest.mark.parametrize("probe", ["enumeration", "alias"])
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
@pytest.mark.parametrize("wrapper_exits", [False, True], ids=["wrapper-waits", "wrapper-exits"])
async def test_model_probe_interrupt_terminates_wrapper_children(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    probe: str,
    cancel: bool,
    wrapper_exits: bool,
) -> None:
    """Timeout and cancellation stop wrapper children holding the probe's pipes."""
    child_pid_path = tmp_path / "child.pid"
    registered_path = tmp_path / "registered"
    remember_process_group = _proc.remember_process_group
    processes: list[asyncio.subprocess.Process] = []

    def register(process: asyncio.subprocess.Process) -> None:
        remember_process_group(process)
        processes.append(process)
        registered_path.touch()

    monkeypatch.setattr(_proc, "remember_process_group", register)
    wrapper = textwrap.dedent("""\
        import os, subprocess, sys, time
        from pathlib import Path
        while not Path(sys.argv[2]).exists():
            time.sleep(0.01)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        # Publish readiness only once both PIDs can be read.
        pending_pid_path = Path(sys.argv[1]).with_suffix(".tmp")
        pending_pid_path.write_text(f"{child.pid} {os.getpid()}")
        pending_pid_path.replace(sys.argv[1])
        if sys.argv[3] == "wait":
            child.wait()
        """)
    invocation = (
        sys.executable,
        [
            "-c",
            wrapper,
            str(child_pid_path),
            str(registered_path),
            "exit" if wrapper_exits else "wait",
        ],
        dict(os.environ),
    )
    monkeypatch.setattr(
        claude_native, "_claude_model_probe_invocation", lambda *_args, **_kwargs: invocation
    )
    # Arm the timeout-variant deadline only after the wrapper publishes its
    # child, so a loaded machine cannot reap the wrapper before it is ready.
    # The gate is keyed on the probe's own timeout value; the module's asyncio
    # binding is swapped wholesale so the real asyncio module stays untouched.
    real_timeout = asyncio.timeout

    @contextlib.asynccontextmanager
    async def deadline_after_readiness(delay: float):
        if delay != 0.5:
            async with real_timeout(delay):
                yield
            return
        await poll_until_async(child_pid_path.exists, timeout_s=3)
        async with real_timeout(delay):
            yield

    probe_asyncio = SimpleNamespace(**vars(asyncio))
    probe_asyncio.timeout = deadline_after_readiness
    monkeypatch.setattr(claude_native, "asyncio", probe_asyncio)
    monkeypatch.setattr(claude_native, "_CLAUDE_MODEL_PROBE_TIMEOUT_S", 60.0 if cancel else 0.5)
    task = asyncio.create_task(
        claude_native._run_claude_model_probe(None, stream_input=False)
        if probe == "enumeration"
        else claude_native._resolve_claude_model_alias(None, "opus")
    )
    child = None
    try:
        await poll_until_async(child_pid_path.exists, timeout_s=3)
        child_pid, wrapper_pid = map(int, child_pid_path.read_text().split())
        with contextlib.suppress(psutil.NoSuchProcess):
            child = psutil.Process(child_pid)
        if wrapper_exits:
            await poll_until_async(lambda: not _proc.process_alive(wrapper_pid), timeout_s=1)
        if cancel:
            task.cancel()
        await asyncio.wait({task}, timeout=3)
        assert task.done(), "interrupted probe left a wrapper child holding its pipes open"
        if cancel:
            assert task.cancelled()
        else:
            assert task.result() == (None if probe == "enumeration" else {})
        assert processes[0].returncode is not None, "probe supervisor was left running"
        if child is not None:
            await poll_until_async(lambda: not _proc.process_alive(child.pid), timeout_s=1)
    finally:
        # Cancel even when setup fails before the interruption assertion.
        task.cancel()
        # Release inherited pipes if only the wrapper was terminated.
        if child is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)


@pytest.mark.parametrize("credential", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_stored_catalog_does_not_validate_launch_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, credential: str
) -> None:
    """Reading a catalog must not run the terminal's auth-environment validation."""
    isolate_provider_resolution(monkeypatch, tmp_path / "config")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    config = claude_native.ClaudeNativeUcodeConfig(
        env={credential: "test-credential"}, api_key_helper="printf test-token"
    )
    rows = [{"id": "opus", "model": "gateway-opus", "isDefault": True}]
    fingerprint = claude_native.claude_catalog_fingerprint(config)
    model_catalog_store.write_catalog("claude-native", fingerprint, rows)

    assert claude_native.stored_claude_catalog_rows(config) == rows
    assert claude_native.stored_claude_picker_values(config) == ["opus"]
    assert not claude_native.claude_launch_catalog_is_stale(config)
    with pytest.raises(RuntimeError, match="apiKeyHelper is configured"):
        claude_native._claude_model_probe_invocation(config)


def _stub_picker(
    monkeypatch: pytest.MonkeyPatch,
    models: list[dict[str, Any]] | None,
    *,
    default: str = "claude-opus-5",
    control_failure: str | None = None,
    legacy_failure: bool = False,
    help_text: str = "Usage: /model <name>. Available: opus, fable, best, fable[1m], default, "
    "or a full model ID.",
) -> list[tuple[str, ...]]:
    launches: list[tuple[str, ...]] = []
    events = [
        {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": "model-catalog",
                "response": {"models": models},
            },
        },
        {"type": "system", "subtype": "init", "model": default},
        {
            "type": "result",
            "result": f"Current model: `Opus 5`\n{help_text}",
        },
    ]

    class Process:
        pid = None
        returncode = 0

        def __init__(self, alias: str | None) -> None:
            self.alias = alias

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            if input is None:
                if self.alias is not None:
                    model = "claude-fable-5-1" if "fable" in self.alias else "claude-opus-5"
                    return json.dumps(
                        {"type": "system", "subtype": "init", "model": model}
                    ).encode(), b""
                if legacy_failure:
                    self.returncode = 1
                    return b"", b"probe failed"
                return "\n".join(json.dumps(event) for event in events[1:]).encode(), b""
            if control_failure == "timeout":
                self.returncode = None
                raise TimeoutError
            if control_failure == "cancelled":
                self.returncode = None
                raise asyncio.CancelledError
            if control_failure == "exit":
                self.returncode = 1
                return b"", b"unsupported control request"
            if control_failure == "unsupported":
                return json.dumps(
                    {
                        "type": "control_response",
                        "response": {"subtype": "error", "request_id": "model-catalog"},
                    }
                ).encode(), b""
            requests = [json.loads(line) for line in input.splitlines()]
            assert requests[0] == {
                "type": "control_request",
                "request_id": "model-catalog",
                "request": {"subtype": "initialize"},
            }
            assert requests[1]["message"] == {"role": "user", "content": "/model"}
            if control_failure == "after_picker":
                self.returncode = 1
            return "\n".join(json.dumps(event) for event in events).encode(), b""

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            assert self.returncode == -9
            return self.returncode

    async def spawn(command: str, *args: str, **kwargs: Any) -> Process:
        launches.append((command, *args))
        alias = args[args.index("--model") + 1] if "--model" in args else None
        if "--input-format" in args:
            assert kwargs["stdin"] == asyncio.subprocess.PIPE
        return Process(alias)

    monkeypatch.setattr(
        claude_native,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "create_subprocess_exec": spawn}),
    )
    return launches


@pytest.mark.parametrize("control_failure", [None, "after_picker"])
@pytest.mark.parametrize("disabled_row", [False, True], ids=["hidden", "disabled"])
async def test_catalog_excludes_unavailable_fable(
    monkeypatch: pytest.MonkeyPatch, disabled_row: bool, control_failure: str | None
) -> None:
    models: list[dict[str, Any]] = [
        {"value": "default", "resolvedModel": "claude-opus-5", "displayName": "Default"},
        {"value": "opus", "resolvedModel": "claude-opus-5", "displayName": "Opus 5"},
    ]
    if disabled_row:
        models.append(
            {
                "value": "fable",
                "resolvedModel": "claude-fable-5-1",
                "displayName": "Fable (disabled)",
                "disabled": True,
                "description": "Requires usage credits",
            }
        )
    launches = _stub_picker(monkeypatch, models, control_failure=control_failure)

    assert await claude_native.claude_model_catalog(None) == [
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5", "isDefault": True}
    ]
    assert len(launches) == 1


@pytest.mark.parametrize("default", ["fable", "claude-fable-5-1"])
async def test_catalog_does_not_restore_a_disabled_default(
    monkeypatch: pytest.MonkeyPatch, default: str
) -> None:
    _stub_picker(
        monkeypatch,
        [{"value": "fable", "resolvedModel": "claude-fable-5-1", "disabled": True}],
        default=default,
    )
    assert await claude_native.claude_model_catalog(None) == []


@pytest.mark.parametrize("configured", [False, True])
async def test_catalog_uses_cli_managed_picker_for_every_launch_config(
    monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    _stub_picker(
        monkeypatch,
        [{"value": "gateway-opus", "resolvedModel": "gateway-opus", "displayName": "Opus"}],
        default="gateway-opus",
    )
    # Managed-file rows alone cannot describe the CLI's availability decisions.
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.claude_managed_model_picker",
        lambda: (("fable", "Fable"), ("gateway-opus", "Opus")),
    )
    config = (
        claude_native.ClaudeNativeUcodeConfig(env={}, model="gateway-opus") if configured else None
    )
    assert await claude_native.claude_model_catalog(config) == [
        {"id": "gateway-opus", "model": "gateway-opus", "displayName": "Opus", "isDefault": True}
    ]


@pytest.mark.parametrize("failure", [None, "unsupported", "exit", "timeout"])
async def test_catalog_falls_back_for_older_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str | None
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        json.dumps({"harness": {"claude-native": {"command": "claude-wrapper", "args": ["--"]}}})
    )
    launches = _stub_picker(
        monkeypatch,
        None,
        control_failure=failure,
        help_text="Available: `opus`, default, or a full model ID.",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.claude_managed_model_picker",
        lambda: (("fable", "Fable"),),
    )
    assert await claude_native.claude_model_catalog(None) == [
        {"id": "opus", "model": "claude-opus-5", "displayName": "opus", "isDefault": True}
    ]
    assert len(launches) == 3
    assert "--input-format" in launches[0]
    prefix = _proc.pipe_supervised_command("claude-wrapper", "--", "-p", "/model")
    assert launches[1][: len(prefix)] == prefix
    assert "--input-format" not in launches[1]
    assert "--model" in launches[2]


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize(
    "models",
    [[], [{"value": "fable", "resolvedModel": "claude-fable-5-1", "disabled": True}]],
    ids=["empty", "disabled-only"],
)
async def test_empty_structured_catalog_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, configured: bool, models: list[dict[str, Any]]
) -> None:
    launches = _stub_picker(monkeypatch, models)
    config = (
        claude_native.ClaudeNativeUcodeConfig(env={}, model="gateway-default")
        if configured
        else None
    )
    assert await claude_native.claude_model_catalog(config) == []
    assert len(launches) == 1


async def test_default_only_structured_picker_keeps_its_enabled_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_picker(monkeypatch, [{"value": "default", "resolvedModel": "claude-opus-5"}])
    assert await claude_native.claude_model_catalog(None) == [
        {
            "id": "claude-opus-5",
            "model": "claude-opus-5",
            "displayName": "Opus 5",
            "isDefault": True,
        }
    ]


async def test_disabled_only_refresh_replaces_the_cached_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(claude_native, "claude_catalog_fingerprint", lambda _: "test-picker")
    model = {"value": "opus", "resolvedModel": "claude-opus-5", "displayName": "Opus 5"}
    _stub_picker(monkeypatch, [model])
    assert await claude_native.claude_launch_catalog(None)

    launches = _stub_picker(monkeypatch, [{**model, "disabled": True}])
    assert await claude_native.claude_reprobed_launch_catalog(None) == []
    assert await claude_native.claude_launch_catalog(None) == []
    assert len(launches) == 1


async def test_legacy_catalog_keeps_observed_default_without_help(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_picker(monkeypatch, None, help_text="")
    assert await claude_native.claude_model_catalog(None) == [
        {
            "id": "claude-opus-5",
            "model": "claude-opus-5",
            "displayName": "Opus 5",
            "isDefault": True,
        }
    ]


async def test_legacy_catalog_failure_preserves_probe_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_picker(monkeypatch, None, legacy_failure=True)
    assert await claude_native.claude_model_catalog(None) is None


async def test_cancelled_catalog_probe_never_starts_a_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches = _stub_picker(monkeypatch, None, control_failure="cancelled")
    with pytest.raises(asyncio.CancelledError):
        await claude_native.claude_model_catalog(None)
    assert len(launches) == 1


async def test_catalog_keeps_enabled_fable_and_future_picker_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_picker(
        monkeypatch,
        [
            {"value": "fable", "resolvedModel": "claude-fable-5-1", "displayName": "Fable 5.1"},
            {"value": "future", "resolvedModel": "vendor-future", "displayName": "Future model"},
        ],
        default="claude-fable-5-1",
    )
    assert await claude_native.claude_model_catalog(None) == [
        {
            "id": "fable",
            "model": "claude-fable-5-1",
            "displayName": "Fable 5.1",
            "isDefault": True,
        },
        {"id": "future", "model": "vendor-future", "displayName": "Future model"},
    ]


def _gateway_config(base_url: str) -> Any:
    family = {"base_url": base_url, "api_key": "test-key"}
    provider = {"kind": "gateway", "anthropic": family}
    entry = load_providers({"providers": {"gateway": provider}})["gateway"]
    config = claude_native._provider_config_for_native_claude(entry)
    assert config is not None
    return config


async def test_catalog_keeps_canonical_rows_for_bare_id_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured gateway whose /v1/models lists bare claude-* ids keeps canonical rows.

    When a gateway provider (e.g. a LiteLLM passthrough) lists bare claude-*
    ids in /v1/models, the catalog keeps the probe's canonical rows instead
    of filtering them as non-canonical. Concrete listed ids are surfaced.
    """

    def _gateway_models_handler(request: httpx.Request) -> httpx.Response:
        """Serve a mock /v1/models listing bare claude-* ids."""
        if request.url.path == "/v1/models":
            # Verify the return_wildcard_routes parameter is sent.
            assert request.url.query == b"return_wildcard_routes=true"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "claude-opus-4", "object": "model"},
                        {"id": "claude-sonnet-4", "object": "model"},
                    ]
                },
            )
        return httpx.Response(404)

    # Mock the probe to return canonical rows.
    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
                {"id": "sonnet", "model": "claude-sonnet-4", "displayName": "Sonnet 4"},
            ],
            default_model="claude-opus-5",
            empty_picker=False,
            disabled_models=set(),
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)

    # Create a gateway provider config with a mock transport.
    config = _gateway_config("https://gateway.example.com")

    # Mock the listing fetch with the gateway handler.
    original_fetch = model_catalog._fetch_openai_compatible_listing

    def _mocked_fetch(
        provider: model_catalog.ResolvedModelProvider,
        *,
        transport: object = None,
        params: object = None,
    ) -> model_catalog.ModelListing:
        return original_fetch(
            provider,
            transport=httpx.MockTransport(_gateway_models_handler),
            params=params,
        )

    monkeypatch.setattr(model_catalog, "_fetch_openai_compatible_listing", _mocked_fetch)

    catalog = await claude_native.claude_model_catalog(config)
    assert catalog is not None
    # Verify canonical rows from the probe are kept.
    ids = [row.get("id") for row in catalog]
    models = [row.get("model") for row in catalog]
    assert "opus" in ids
    assert "sonnet" in ids
    assert "claude-opus-4" in models  # Concrete id from gateway listing
    assert "claude-sonnet-4" in models  # Concrete id from gateway listing


async def test_catalog_drops_bare_rows_when_configured_databricks_listing_is_undetermined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured Databricks AI Gateway whose /v1/models fails keeps no bare claude-* rows.

    The gateway routes only its own namespaced ids, so an undetermined listing
    fails closed there instead of offering aliases that fail at the first turn.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
                {"id": "sonnet", "model": "claude-sonnet-4", "displayName": "Sonnet 4"},
            ],
            default_model="claude-opus-5",
            empty_picker=False,
            disabled_models=set(),
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    original_fetch = model_catalog._fetch_openai_compatible_listing

    def _not_found_fetch(
        provider: model_catalog.ResolvedModelProvider, **kwargs: Any
    ) -> model_catalog.ModelListing:
        kwargs["transport"] = httpx.MockTransport(lambda _request: httpx.Response(404))
        return original_fetch(provider, **kwargs)

    monkeypatch.setattr(model_catalog, "_fetch_openai_compatible_listing", _not_found_fetch)
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.is_databricks_ai_gateway_url",
        lambda url: url == "https://gateway.example/ai-gateway/anthropic",
    )
    config = _gateway_config("https://gateway.example/ai-gateway/anthropic")

    catalog = await claude_native.claude_model_catalog(config)

    assert [row for row in catalog or [] if str(row.get("model", "")).startswith("claude-")] == []


_PASSTHROUGH_PICKER: list[dict[str, Any]] = [
    {"value": "default", "resolvedModel": "claude-opus-5-5[1m]", "displayName": "Default"},
    {"value": "opus[1m]", "resolvedModel": "claude-opus-5-5[1m]", "displayName": "Opus"},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-5", "displayName": "Sonnet"},
    {"value": "haiku", "resolvedModel": "claude-haiku-4-5-20251001", "displayName": "Haiku"},
]
_PASSTHROUGH_ROWS = ["opus[1m]", "sonnet", "haiku"]
_LITELLM_URL = "http://litellm.gateway.example"
_DATABRICKS_GATEWAY_URL = "https://workspace.ai-gateway.example.test/anthropic"
_LITELLM_CREDENTIAL = {
    "ANTHROPIC_AUTH_TOKEN": "sk-ant-oat01-subscription",
    "ANTHROPIC_CUSTOM_HEADERS": "x-litellm-api-key: sk-litellm-virtual",
}
_BEARER_ONLY = {"ANTHROPIC_AUTH_TOKEN": "sk-ant-oat01-subscription"}


def _ambient_gateway(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[httpx.Request], httpx.Response],
    *,
    url: str = _LITELLM_URL,
    env: Mapping[str, str] | None = None,
) -> list[httpx.Request]:
    """No providers entry; the ambient env points Claude Code at a gateway.

    *respond* answers (or fails) the gateway's model listing. Returns the
    requests the gateway received.
    """
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(request)

    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    for name, value in (_LITELLM_CREDENTIAL if env is None else env).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        claude_native,
        "_ambient_gateway_serves_canonical_ids",
        functools.partial(
            claude_native._ambient_gateway_serves_canonical_ids,
            transport=httpx.MockTransport(handler),
        ),
    )
    return requests


def _litellm_listing(request: httpx.Request) -> httpx.Response:
    """LiteLLM hides a ``claude-*`` passthrough route unless wildcard routes are asked for."""
    wildcard = request.url.params.get("return_wildcard_routes") == "true"
    data = [{"id": "claude-*", "object": "model"}] if wildcard else []
    return httpx.Response(200, json={"object": "list", "data": data})


def _lists(*ids: str) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "list", "data": [{"id": mid} for mid in ids]})

    return respond


def _rejects(status: int) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": "listing refused"}})

    return respond


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def _answers(**response: Any) -> Callable[[httpx.Request], httpx.Response]:
    """A 200 with an arbitrary body, for listings that do not parse as a model list."""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **response)

    return respond


@pytest.mark.parametrize(
    ("respond", "url", "env", "kept", "asked"),
    [
        pytest.param(
            _litellm_listing, _LITELLM_URL, None, True, True, id="litellm-wildcard-route"
        ),
        pytest.param(
            _lists("claude-sonnet-5", "gpt-5"),
            _LITELLM_URL,
            None,
            True,
            True,
            id="concrete-claude-id",
        ),
        pytest.param(
            _lists("anthropic/claude-sonnet-5"),
            _LITELLM_URL,
            None,
            False,
            True,
            id="namespaced-only",
        ),
        pytest.param(_unreachable, _LITELLM_URL, None, True, True, id="unreachable"),
        pytest.param(_rejects(401), _LITELLM_URL, None, True, True, id="rejected-401"),
        pytest.param(_lists(), _LITELLM_URL, None, True, True, id="empty-listing"),
        pytest.param(
            _answers(content=b"not json"), _LITELLM_URL, None, True, True, id="invalid-json"
        ),
        pytest.param(
            _answers(json=["claude-*"]), _LITELLM_URL, None, True, True, id="non-object-json"
        ),
        pytest.param(
            _answers(json={"data": {"id": "claude-*"}}),
            _LITELLM_URL,
            None,
            True,
            True,
            id="data-not-a-list",
        ),
        pytest.param(_lists("claude-*"), _LITELLM_URL, {}, True, False, id="no-credential"),
        pytest.param(
            _lists("claude-*"), f"{_LITELLM_URL}:bad", None, True, False, id="malformed-base-url"
        ),
        pytest.param(
            _lists("claude-*"),
            _LITELLM_URL,
            {"ANTHROPIC_CUSTOM_HEADERS": "x-user: José"},
            True,
            False,
            id="non-ascii-custom-header",
        ),
        pytest.param(
            _lists("claude-*"),
            _LITELLM_URL,
            {"ANTHROPIC_AUTH_TOKEN": "sk-ant-ünïcode"},
            True,
            False,
            id="non-ascii-token",
        ),
        pytest.param(
            _unreachable,
            _DATABRICKS_GATEWAY_URL,
            _BEARER_ONLY,
            False,
            True,
            id="databricks-gateway-unreachable",
        ),
        pytest.param(
            _lists("claude-*"),
            _DATABRICKS_GATEWAY_URL,
            {},
            False,
            False,
            id="databricks-gateway-no-credential",
        ),
    ],
)
async def test_catalog_lets_the_ambient_gateway_decide_the_clis_bare_rows(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[httpx.Request], httpx.Response],
    url: str,
    env: Mapping[str, str] | None,
    kept: bool,
    asked: bool,
) -> None:
    """No providers entry; ANTHROPIC_BASE_URL names a gateway.

    The CLI enumerates its picker with bare Anthropic ids either way; whether
    the catalog offers them is the gateway's own call. A bare id or wildcard in
    its listing keeps them, a namespaced-only listing drops them, and an
    unreadable listing keeps them (Claude Code's own picker beats an empty one)
    except on a Databricks Unity Gateway, which routes only its own ids.
    """
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    requests = _ambient_gateway(monkeypatch, respond, url=url, env=env)
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")

    rows = await claude_native.claude_model_catalog(None)

    assert rows is not None
    assert [row["id"] for row in rows] == (_PASSTHROUGH_ROWS if kept else [])
    assert [row["id"] for row in rows if row.get("isDefault") is True] == (
        ["opus[1m]"] if kept else []
    )
    assert bool(requests) is asked


async def test_catalog_asks_the_ambient_gateway_the_way_claude_code_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing request carries Claude Code's own credential and custom headers."""
    requests = _ambient_gateway(monkeypatch, _litellm_listing)
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")

    await claude_native.claude_model_catalog(None)

    (request,) = requests
    assert request.url.host == "litellm.gateway.example"
    assert request.url.path == "/v1/models"
    assert request.url.params["return_wildcard_routes"] == "true"
    assert request.headers["authorization"] == "Bearer sk-ant-oat01-subscription"
    assert request.headers["x-litellm-api-key"] == "sk-litellm-virtual"
    assert request.headers["anthropic-version"]


async def test_catalog_lets_custom_headers_override_the_derived_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit custom header wins over the env-derived one, whatever its case."""
    requests = _ambient_gateway(
        monkeypatch,
        _litellm_listing,
        env={
            "ANTHROPIC_AUTH_TOKEN": "sk-ant-env",
            "ANTHROPIC_CUSTOM_HEADERS": (
                "authorization: Bearer custom\nANTHROPIC-VERSION: 2024-01-01"
            ),
        },
    )
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")

    await claude_native.claude_model_catalog(None)

    (request,) = requests
    assert request.headers.get_list("authorization") == ["Bearer custom"]
    assert request.headers.get_list("anthropic-version") == ["2024-01-01"]


async def test_launch_catalog_reprobes_when_the_ambient_credential_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A different key for the same gateway URL must not reuse a persisted empty answer."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")
    _ambient_gateway(
        monkeypatch,
        _lists("anthropic/claude-sonnet-5"),
        env={"ANTHROPIC_AUTH_TOKEN": "sk-key-scoped-to-namespaced-routes"},
    )
    assert await claude_native.claude_launch_catalog(None) == []

    _ambient_gateway(
        monkeypatch, _litellm_listing, env={"ANTHROPIC_AUTH_TOKEN": "sk-key-scoped-to-claude"}
    )
    rows = await claude_native.claude_launch_catalog(None)

    assert rows is not None
    assert [row["id"] for row in rows] == _PASSTHROUGH_ROWS


_MANAGED_GATEWAY_ENV = {
    "ANTHROPIC_BASE_URL": "http://managed.gateway.example",
    "ANTHROPIC_AUTH_TOKEN": "sk-managed",
}
_USER_GATEWAY_ENV = {
    "ANTHROPIC_BASE_URL": "http://user.gateway.example",
    "ANTHROPIC_AUTH_TOKEN": "sk-user",
}
_CLEARED_CREDENTIAL = {
    "ANTHROPIC_AUTH_TOKEN": "",
    "ANTHROPIC_API_KEY": "",
    "ANTHROPIC_CUSTOM_HEADERS": "",
}
_LISTING_CREDENTIAL_HEADERS = ("authorization", "x-api-key", "x-shell-key")


@pytest.mark.parametrize(
    ("managed_env", "user_env", "asked"),
    [
        pytest.param(
            _MANAGED_GATEWAY_ENV,
            {},
            (
                "managed.gateway.example",
                {"authorization": "Bearer sk-managed", "x-shell-key": "shell-secret"},
            ),
            id="managed-over-shell",
        ),
        pytest.param(
            {},
            _USER_GATEWAY_ENV,
            (
                "user.gateway.example",
                {"authorization": "Bearer sk-user", "x-shell-key": "shell-secret"},
            ),
            id="user-over-shell",
        ),
        pytest.param(
            _MANAGED_GATEWAY_ENV,
            _USER_GATEWAY_ENV,
            (
                "managed.gateway.example",
                {"authorization": "Bearer sk-managed", "x-shell-key": "shell-secret"},
            ),
            id="managed-over-user",
        ),
        pytest.param(
            {},
            {**_USER_GATEWAY_ENV, **_CLEARED_CREDENTIAL},
            None,
            id="user-empty-override",
        ),
        pytest.param(
            {**_MANAGED_GATEWAY_ENV, **_CLEARED_CREDENTIAL},
            _USER_GATEWAY_ENV,
            None,
            id="managed-empty-override",
        ),
        pytest.param(
            {},
            {**_USER_GATEWAY_ENV, "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_API_KEY": "sk-user-api"},
            ("user.gateway.example", {"x-api-key": "sk-user-api", "x-shell-key": "shell-secret"}),
            id="user-clears-only-the-bearer",
        ),
        pytest.param(
            {
                "ANTHROPIC_BASE_URL": "http://managed.gateway.example",
                "ANTHROPIC_CUSTOM_HEADERS": "",
            },
            _USER_GATEWAY_ENV,
            ("managed.gateway.example", {"authorization": "Bearer sk-user"}),
            id="managed-clears-only-the-headers",
        ),
    ],
)
async def test_catalog_asks_the_settings_gateway_over_the_shell_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    managed_env: dict[str, str],
    user_env: dict[str, str],
    asked: tuple[str, dict[str, str]] | None,
) -> None:
    """Discovery asks the gateway Claude Code launches against, with the credential it sends.

    Each variable comes from managed settings, else user settings, else the
    shell; a settings value of ``""`` clears it. With no credential left,
    nothing is asked and the CLI's rows stay.
    """
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"env": managed_env}))
    user_config = tmp_path / "user-claude-config"
    user_config.mkdir()
    (user_config / "settings.json").write_text(json.dumps({"env": user_env}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user_config))
    requests = _ambient_gateway(
        monkeypatch,
        _lists("anthropic/claude-sonnet-5"),
        url="http://shell.gateway.example",
        env={
            "ANTHROPIC_AUTH_TOKEN": "sk-shell",
            "ANTHROPIC_CUSTOM_HEADERS": "x-shell-key: shell-secret",
        },
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed,))
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")

    rows = await claude_native.claude_model_catalog(None)

    assert rows is not None
    assert [row["id"] for row in rows] == ([] if asked else _PASSTHROUGH_ROWS)
    sent = [
        (
            request.url.host,
            {
                name: request.headers[name]
                for name in _LISTING_CREDENTIAL_HEADERS
                if name in request.headers
            },
        )
        for request in requests
    ]
    assert sent == ([asked] if asked else [])


async def test_catalog_sends_an_api_key_only_credential_as_x_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``ANTHROPIC_API_KEY`` alone authenticates the listing the way Claude Code does."""
    requests = _ambient_gateway(monkeypatch, _litellm_listing, env={"ANTHROPIC_API_KEY": "sk-api"})
    _stub_picker(monkeypatch, _PASSTHROUGH_PICKER, default="claude-opus-5-5[1m]")

    rows = await claude_native.claude_model_catalog(None)

    assert rows is not None
    assert [row["id"] for row in rows] == _PASSTHROUGH_ROWS
    (request,) = requests
    assert request.headers["x-api-key"] == "sk-api"
    assert "authorization" not in request.headers
