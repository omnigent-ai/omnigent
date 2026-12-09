"""Unit tests for the deployment data-handling controls."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.entities.conversation import ITEM_TYPE_TO_DATA_CLS
from omnigent.server import app as app_module
from omnigent.server.data_controls import (
    ALLOW_DOWNLOADS_ENV,
    CONTENT_SECURITY_POLICY_ENV,
    INCLUDE_OUTPUTS_ENV,
    OUTPUT_FREE_ITEM_TYPES,
    OUTPUT_FREE_SESSION_KEYS,
    OUTPUT_ITEM_TYPES,
    OUTPUT_OMITTED,
    OUTPUT_SESSION_KEYS,
    ContentSecurityPolicyMode,
    DataControls,
    IncludeOutputs,
    content_security_policy,
    inline_script_hashes,
    load_data_controls,
    omit_item_outputs,
    omit_session_outputs,
)
from omnigent.server.server_config import ServerConfigError


def test_defaults_change_nothing() -> None:
    controls = load_data_controls({}, environ={})
    assert controls == DataControls()
    assert controls.export_includes_outputs(True)
    assert not controls.export_includes_outputs(False)
    assert controls.info() == {
        "include_outputs": "request",
        "allow_downloads": True,
        "content_security_policy": "off",
    }


@pytest.mark.parametrize(
    ("section", "environ", "expected"),
    [
        (
            {
                "include_outputs": "never",
                "allow_downloads": False,
                "content_security_policy": "enforce",
            },
            {},
            DataControls(IncludeOutputs.NEVER, False, ContentSecurityPolicyMode.ENFORCE),
        ),
        # YAML 1.1 reads a bare ``off`` as false and ``on`` as true.
        ({"content_security_policy": False}, {}, DataControls()),
        (
            {"content_security_policy": True},
            {},
            DataControls(content_security_policy=ContentSecurityPolicyMode.ENFORCE),
        ),
        (
            {"content_security_policy": "report_only", "allow_downloads": "no"},
            {},
            DataControls(
                allow_downloads=False,
                content_security_policy=ContentSecurityPolicyMode.REPORT_ONLY,
            ),
        ),
        # An environment variable overrides the file.
        (
            {"include_outputs": "request", "allow_downloads": True},
            {
                "OMNIGENT_EXPORT_INCLUDE_OUTPUTS": "NEVER",
                "OMNIGENT_ALLOW_DOWNLOADS": "0",
                "OMNIGENT_CONTENT_SECURITY_POLICY": "report-only",
            },
            DataControls(IncludeOutputs.NEVER, False, ContentSecurityPolicyMode.REPORT_ONLY),
        ),
        (
            {},
            {"OMNIGENT_CONTENT_SECURITY_POLICY": "true"},
            DataControls(content_security_policy=ContentSecurityPolicyMode.ENFORCE),
        ),
        # A blank variable does not override the file.
        (
            {"include_outputs": "never"},
            {"OMNIGENT_EXPORT_INCLUDE_OUTPUTS": " "},
            DataControls(include_outputs=IncludeOutputs.NEVER),
        ),
    ],
    ids=["config", "yaml-off", "yaml-on", "aliases", "env-wins", "env-true", "blank-env"],
)
def test_reads_the_config_and_environment(
    section: dict[str, Any], environ: dict[str, str], expected: DataControls
) -> None:
    assert load_data_controls({"data_controls": section}, environ=environ) == expected


@pytest.mark.parametrize(
    ("config", "environ", "message"),
    [
        ({"data_controls": ["never"]}, {}, "data_controls must be a mapping"),
        ({"data_controls": {"include_outputs": "always"}}, {}, "include_outputs"),
        ({"data_controls": {"allow_downloads": "maybe"}}, {}, "allow_downloads"),
        ({"data_controls": {"content_security_policy": "strict"}}, {}, "content_security_policy"),
        ({}, {"OMNIGENT_ALLOW_DOWNLOADS": "nope"}, "OMNIGENT_ALLOW_DOWNLOADS"),
    ],
)
def test_an_invalid_value_fails_loudly(
    config: dict[str, Any], environ: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        load_data_controls(config, environ=environ)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (
            {"id": "fco_1", "type": "function_call_output", "call_id": "c1", "output": "secret"},
            {
                "id": "fco_1",
                "type": "function_call_output",
                "call_id": "c1",
                "output": OUTPUT_OMITTED,
            },
        ),
        (
            {"type": "terminal_command", "kind": "output", "stdout": "secret", "stderr": "err"},
            {
                "type": "terminal_command",
                "kind": "output",
                "stdout": OUTPUT_OMITTED,
                "stderr": None,
            },
        ),
        (
            {"type": "terminal_command", "kind": "input", "input": "cat secrets"},
            {"type": "terminal_command", "kind": "input", "input": "cat secrets"},
        ),
        (
            {
                "type": "native_tool",
                "item": {"type": "code_interpreter_call", "id": "ci_1", "outputs": ["secret"]},
            },
            {"type": "native_tool", "item": {"type": "code_interpreter_call", "id": "ci_1"}},
        ),
        (
            {"type": "function_call", "name": "shell", "arguments": '{"cmd": "ls"}'},
            {"type": "function_call", "name": "shell", "arguments": '{"cmd": "ls"}'},
        ),
        (
            {
                "type": "compaction",
                "summary": "Loaded the data.",
                "compacted_messages": [{"role": "tool", "content": "secret"}],
            },
            {"type": "compaction", "summary": "Loaded the data.", "compacted_messages": None},
        ),
        (
            {"type": "slash_command", "name": "status", "arguments": "", "output": "secret"},
            {"type": "slash_command", "name": "status", "arguments": "", "output": OUTPUT_OMITTED},
        ),
        (
            {"id": "x_1", "type": "future_tool_result", "status": "completed", "data": "secret"},
            {"id": "x_1", "type": "future_tool_result", "status": "completed"},
        ),
        # Harnesses build error text from caught exceptions, which can quote
        # CLI stderr or pane text on any line.
        (
            {
                "type": "error",
                "source": "execution",
                "code": "start_failed",
                "title": "Model unavailable",
                "message": f"Codex exited; stderr: Error ID: err_{'b' * 32} | secret"
                f" Error ID: err_{'a' * 32}.",
                "cause": "Model unavailable: secret",
                "remediation": "Run `secret-token-cmd`.",
            },
            {
                "type": "error",
                "source": "execution",
                "code": "start_failed",
                "title": "Model unavailable",
                "message": f"{OUTPUT_OMITTED} Error ID: err_{'a' * 32}.",
                "cause": None,
                "remediation": None,
            },
        ),
        (
            {"type": "error", "source": "llm", "code": "rate_limit", "message": "Slow\rsecret"},
            {"type": "error", "source": "llm", "code": "rate_limit", "message": OUTPUT_OMITTED},
        ),
    ],
    ids=[
        "function-output",
        "terminal-output",
        "terminal-input",
        "native-tool",
        "call",
        "compaction",
        "slash-command",
        "unknown-type",
        "error-with-output",
        "error-without-id",
    ],
)
def test_omit_item_outputs(item: dict[str, Any], expected: dict[str, Any]) -> None:
    original = copy.deepcopy(item)
    assert omit_item_outputs(item) == expected
    assert item == original


def _error_item(message: str) -> dict[str, Any]:
    return {"type": "error", "source": "execution", "code": "start_failed", "message": message}


def test_omit_item_outputs_drops_captured_native_terminal_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The runner's unclassified startup failure carries the pane text; an export drops it."""
    from omnigent.runner.native.orchestration import _native_terminal_start_error_payload
    from omnigent.terminals.registry import TerminalExitedDuringLaunch, TerminalInstance

    monkeypatch.setenv("OMNIGENT_HARNESS_STDERR_ENABLED", "1")
    instance = TerminalInstance(
        name="pi",
        session_key="main",
        socket_path=tmp_path / "terminal.sock",
        private_dir=tmp_path,
        command="pi",
    )
    instance._remember_exit_status("1 3")
    monkeypatch.setattr(instance, "last_exit_text", lambda: "pane secret")
    payload = _native_terminal_start_error_payload(
        TerminalExitedDuringLaunch(instance), "Pi", session_id="conv_1"
    )
    assert "pane secret" in payload["message"]

    error_id = payload["message"].rsplit("Error ID: ", 1)[1]

    exported = omit_item_outputs(_error_item(payload["message"]))

    assert exported["message"] == f"{OUTPUT_OMITTED} Error ID: {error_id}"


@pytest.mark.asyncio
async def test_omit_item_outputs_drops_claude_sdk_cli_stderr() -> None:
    """A claude-sdk connect failure quotes the CLI's stderr; an export drops it."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _FailingClient:
        def __init__(self, options: Any) -> None:
            self._stderr = options.stderr
            self._query = None
            self._transport = None

        async def connect(self) -> None:
            self._stderr("stderr secret\n")
            raise RuntimeError("Command failed with exit code 1")

        async def disconnect(self) -> None:
            pass

    class _StubSDK:
        ClaudeSDKClient = _FailingClient

    with pytest.raises(RuntimeError) as failure:
        await ClaudeSDKExecutor()._get_or_create_client(
            _StubSDK,  # type: ignore[arg-type]
            session_key="conv_1",
            options=type("Options", (), {"stderr": None})(),
            model=None,
        )
    assert "stderr secret" in str(failure.value)

    exported = omit_item_outputs(_error_item(str(failure.value)))
    # The status relay also stores the failure on the session, which exports first.
    session = omit_session_outputs(
        {
            "labels": {"omnigent.last_task_error_message": str(failure.value)},
            "last_task_error": {"code": "executor_error", "message": str(failure.value)},
        }
    )

    assert exported["message"] == OUTPUT_OMITTED
    assert "stderr secret" not in json.dumps(session)


@pytest.mark.parametrize(
    "item",
    [
        {"type": "function_call_output", "call_id": "c1", "output": "secret"},
        {"type": "terminal_command", "kind": "output", "stdout": "secret", "stderr": "err"},
        {"type": "native_tool", "item": {"type": "web_search_call", "id": "ws_1", "x": 1}},
        {
            "type": "compaction",
            "summary": "Loaded the data.",
            "last_item_id": "msg_1",
            "token_count": 12,
            "compacted_messages": [{"role": "tool", "content": "secret"}],
        },
        {"type": "slash_command", "agent": "a", "name": "status", "arguments": "", "output": "x"},
        _error_item("Failed.\nCLI stderr:\nsecret"),
    ],
    ids=["function-output", "terminal-output", "native-tool", "compaction", "slash", "error"],
)
def test_a_redacted_item_still_imports(item: dict[str, Any]) -> None:
    """``omnigent session import`` accepts every record an export redacted."""
    from omnigent.cli import _import_item_payload

    redacted = omit_item_outputs({"id": "item_1", "status": "completed", **item})
    assert redacted != {"id": "item_1", "status": "completed", **item}

    assert _import_item_payload(redacted)["type"] == item["type"]


def test_every_item_type_has_an_export_decision() -> None:
    """A new item type must be classified before it can carry outputs into exports."""
    assert set(ITEM_TYPE_TO_DATA_CLS) == OUTPUT_FREE_ITEM_TYPES | OUTPUT_ITEM_TYPES
    assert not OUTPUT_FREE_ITEM_TYPES & OUTPUT_ITEM_TYPES


def test_omit_session_outputs() -> None:
    """The session line keeps ids and settings but none of the captured error text."""
    error_id = f"err_{'d' * 32}"
    message = f"Pi exited; last output: secret Error ID: {error_id}"
    session: dict[str, Any] = {
        "id": "conv_1",
        "agent_id": "agent_1",
        "title": "Count rows",
        "workspace": "/repo",
        "items": [{"type": "function_call_output", "output": "secret"}],
        "labels": {
            "team": "data",
            "omnigent.last_task_error_code": "native_start_failed",
            "omnigent.last_task_error_title": "Pi exited during launch",
            "omnigent.last_task_error_message": message,
            "omnigent.last_task_error_cause": "secret",
            "omnigent.last_task_error_remediation": "secret",
            "omnigent.last_task_error_future_text": "secret",
            "omnigent.last_task_error_runner_id": "runner_1",
        },
        "last_task_error": {
            "code": "native_start_failed",
            "title": "Pi exited during launch",
            "agent_name": "analyst",
            "item_id": "msg_1",
            "message": message,
            "cause": "secret",
            "remediation": "secret",
        },
        "inference_error": "secret",
        "mcp_startup": {"files": {"status": "failed", "error": "secret"}},
        "sandbox_status": {"stage": "failed", "error": "secret"},
        "pending_elicitations": [{"message": "secret"}],
        "future_field": "secret",
    }
    original = copy.deepcopy(session)

    assert omit_session_outputs(session) == {
        "id": "conv_1",
        "agent_id": "agent_1",
        "title": "Count rows",
        "workspace": "/repo",
        "items": [],
        "labels": {
            "team": "data",
            "omnigent.last_task_error_code": "native_start_failed",
            "omnigent.last_task_error_title": "Pi exited during launch",
            "omnigent.last_task_error_message": f"{OUTPUT_OMITTED} Error ID: {error_id}.",
            "omnigent.last_task_error_runner_id": "runner_1",
        },
        "last_task_error": {
            "code": "native_start_failed",
            "title": "Pi exited during launch",
            "agent_name": "analyst",
            "item_id": "msg_1",
            "message": f"{OUTPUT_OMITTED} Error ID: {error_id}.",
        },
        "inference_error": None,
        "mcp_startup": None,
        "sandbox_status": None,
        "pending_elicitations": [],
    }
    assert session == original


def test_omit_session_outputs_keeps_a_cleared_error_cleared() -> None:
    session = {"labels": {"omnigent.last_task_error_message": ""}, "last_task_error": None}
    assert omit_session_outputs(session) == session


def test_every_session_field_has_an_export_decision() -> None:
    """A new snapshot field must be classified before an output-free export carries it."""
    from omnigent.server.routes._sessions import common
    from omnigent.server.schemas import SessionResponse

    assert set(SessionResponse.model_fields) == OUTPUT_FREE_SESSION_KEYS | OUTPUT_SESSION_KEYS
    assert not OUTPUT_FREE_SESSION_KEYS & OUTPUT_SESSION_KEYS
    error_labels = [value for name, value in vars(common).items() if "_LAST_TASK_ERROR_" in name]
    assert error_labels
    assert all(label.startswith("omnigent.last_task_error_") for label in error_labels)


def test_inline_script_hashes_cover_only_inline_scripts() -> None:
    body = 'window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";'
    html = (
        f"<head><script>{body}</script>"
        '<script type="module" crossorigin src="/assets/index.js"></script>'
        '<script data-src="x">late()</script></head>'
    )
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    late = base64.b64encode(hashlib.sha256(b"late()").digest()).decode()
    assert inline_script_hashes(html) == [f"'sha256-{digest}'", f"'sha256-{late}'"]


def _web_ui(tmp_path: Path) -> Path:
    dist = tmp_path / "web-ui"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><head><script type="module" src="./assets/index.js"></script>'
        "</head><body></body></html>"
    )
    (dist / "assets" / "index.js").write_text("console.log('hi');")
    return dist


async def _get(
    app: Any, *paths: str, headers: dict[str, str] | None = None
) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return [await client.get(path, headers=headers) for path in paths]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "header"),
    [
        (ContentSecurityPolicyMode.ENFORCE, "content-security-policy"),
        (ContentSecurityPolicyMode.REPORT_ONLY, "content-security-policy-report-only"),
    ],
)
async def test_spa_html_carries_the_policy(
    tmp_path: Path, mode: ContentSecurityPolicyMode, header: str
) -> None:
    """Every HTML response carries the policy, with the base-path script hashed; assets don't."""
    spa = app_module._SPAStaticFiles(
        directory=_web_ui(tmp_path),
        html=True,
        base_path="/proxy/6767",
        content_security_policy=mode,
    )
    root, deep, asset = await _get(spa, "/", "/c/conv_abc", "/assets/index.js")

    script_hashes = inline_script_hashes(root.text)
    assert len(script_hashes) == 1  # the injected base-path global
    for response in (root, deep):
        assert response.status_code == 200
        assert response.headers[header] == content_security_policy(script_hashes)
    assert header not in asset.headers
    other = {"content-security-policy", "content-security-policy-report-only"} - {header}
    assert not other & set(root.headers)

    (revalidated,) = await _get(spa, "/", headers={"if-none-match": root.headers["etag"]})
    assert revalidated.status_code == 304
    assert revalidated.headers[header] == root.headers[header]


@pytest.mark.asyncio
async def test_changing_the_mode_invalidates_cached_html(tmp_path: Path) -> None:
    """A browser revalidating a page cached under one mode gets a fresh 200 under another."""
    dist = _web_ui(tmp_path)
    etags = {}
    for mode in ContentSecurityPolicyMode:
        spa = app_module._SPAStaticFiles(directory=dist, html=True, content_security_policy=mode)
        (root,) = await _get(spa, "/")
        etags[mode] = root.headers["etag"]
    assert len(set(etags.values())) == len(etags)

    off = app_module._SPAStaticFiles(directory=dist, html=True)
    (revalidated,) = await _get(
        off, "/", headers={"if-none-match": etags[ContentSecurityPolicyMode.ENFORCE]}
    )
    assert revalidated.status_code == 200
    assert "content-security-policy" not in revalidated.headers


@pytest.mark.asyncio
async def test_spa_html_has_no_policy_by_default(tmp_path: Path) -> None:
    spa = app_module._SPAStaticFiles(directory=_web_ui(tmp_path), html=True)
    (root,) = await _get(spa, "/")
    assert root.status_code == 200
    assert "content-security-policy" not in root.headers
    assert "content-security-policy-report-only" not in root.headers


def test_policy_allows_wasm_but_not_script_eval() -> None:
    policy = dict(
        directive.split(" ", 1)
        for directive in content_security_policy(["'sha256-abc'"]).split("; ")
    )
    sources = policy["script-src"].split()
    assert sources[:3] == ["'self'", "'wasm-unsafe-eval'", "'sha256-abc'"]
    assert all(source.startswith("'sha256-") for source in sources[3:])
    assert "'unsafe-eval'" not in policy["script-src"]
    assert "'unsafe-inline'" not in policy["script-src"]
    assert policy["object-src"] == "'none'"
    assert policy["img-src"] == "'self' data: blob:"


def _create_app(db_uri: str, tmp_path: Path, server_config: dict[str, Any] | None) -> Any:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        server_config=server_config,
    )


@pytest.mark.asyncio
async def test_create_app_wires_the_configured_policy(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``data_controls`` config block reaches the SPA mount and ``/v1/info``."""
    del runtime_init
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", _web_ui(tmp_path))
    app = _create_app(db_uri, tmp_path, {"data_controls": {"content_security_policy": "enforce"}})
    root, info = await _get(app, "/", "/v1/info")

    assert root.headers["content-security-policy"] == content_security_policy()
    assert "content-security-policy" not in info.headers
    assert info.json()["data_controls"]["content_security_policy"] == "enforce"


_RESTRICTED_CONFIG = (
    "data_controls:\n"
    "  include_outputs: never\n"
    "  allow_downloads: false\n"
    "  content_security_policy: enforce\n"
)


@pytest.fixture
def _no_control_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (INCLUDE_OUTPUTS_ENV, ALLOW_DOWNLOADS_ENV, CONTENT_SECURITY_POLICY_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "data" / "creds"))
    (tmp_path / "data").mkdir()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_control_overrides")
async def test_create_app_reads_the_controls_from_the_config_file(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a passed-in config, startup reads the selected file's restrictions."""
    del runtime_init
    config = tmp_path / "server.yaml"
    config.write_text(_RESTRICTED_CONFIG)
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))

    (info,) = await _get(_create_app(db_uri, tmp_path, None), "/v1/info")

    assert info.json()["data_controls"] == {
        "include_outputs": "never",
        "allow_downloads": False,
        "content_security_policy": "enforce",
    }


@pytest.mark.parametrize(
    ("location", "contents", "message"),
    [
        ("selected", _RESTRICTED_CONFIG + "admins: [unclosed\n", "could not be read"),
        ("discovered", _RESTRICTED_CONFIG + "admins: [unclosed\n", "could not be read"),
        ("selected", "- data_controls\n", "must be a YAML mapping"),
        ("selected", None, "could not be read"),
        ("selected-directory", None, "could not be read"),
        ("selected-bytes", None, "could not be read"),
    ],
    ids=["malformed", "malformed-discovered", "non-mapping", "missing", "unreadable", "not-utf8"],
)
@pytest.mark.usefixtures("_no_control_overrides")
def test_create_app_refuses_a_config_file_it_cannot_use(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    contents: str | None,
    message: str,
) -> None:
    """A selected or discovered file that can't be used stops startup, not the controls."""
    del runtime_init
    config = tmp_path / "data" / "config.yaml"
    if location == "selected-directory":
        config.mkdir()
    if location == "selected-bytes":
        config.write_bytes(b"data_controls:\n  include_outputs: \xff\xfe\n")
    if contents is not None:
        config.write_text(contents)
    if location != "discovered":
        monkeypatch.setenv("OMNIGENT_CONFIG", str(config))

    with pytest.raises(ServerConfigError, match=message):
        _create_app(db_uri, tmp_path, None)
