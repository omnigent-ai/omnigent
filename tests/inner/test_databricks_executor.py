"""Tests for DatabricksExecutor with a mock OpenAI client."""

import asyncio
import builtins
import datetime as dt
import json
import os
import sys
import threading
import unittest
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import databricks.sdk.config as _sdk_config_mod

from omnigent.inner.databricks_executor import (
    DatabricksExecutor,
    _convert_messages,
    _convert_tools_to_openai,
)
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    TextChunk,
    ToolCallRequest,
    TurnComplete,
)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


# ---------------------------------------------------------------------------
# Fake streaming response objects (mimicking OpenAI streaming types)
# ---------------------------------------------------------------------------


@dataclass
class FakeFunctionDelta:
    name: str | None = None
    arguments: str | None = None


@dataclass
class FakeToolCallDelta:
    index: int = 0
    function: FakeFunctionDelta | None = None


@dataclass
class FakeDelta:
    """
    Minimal stream-delta test double for DatabricksExecutor.

    :param content: Raw ``delta.content`` payload, e.g. ``"hello"`` or
        ``[{"type": "reasoning", "summary": [...]}]``.
    :param tool_calls: Optional streamed tool-call deltas.
    """

    content: Any = None
    tool_calls: list[FakeToolCallDelta] | None = None


@dataclass
class FakeStreamChoice:
    delta: FakeDelta = field(default_factory=FakeDelta)
    index: int = 0
    finish_reason: str | None = None


@dataclass
class FakeStreamChunk:
    choices: list[FakeStreamChoice] = field(default_factory=list)


def _make_text_stream(text: str) -> list[FakeStreamChunk]:
    """Create a stream that yields text content then stops."""
    chunks = []
    # Yield text in a single chunk for simplicity
    if text:
        chunks.append(FakeStreamChunk(choices=[FakeStreamChoice(delta=FakeDelta(content=text))]))
    # Final chunk with finish_reason=stop
    chunks.append(FakeStreamChunk(choices=[FakeStreamChoice(finish_reason="stop")]))
    return chunks


def _make_tool_call_stream(
    tool_calls: list[tuple[str, str]],
    text: str | None = None,
) -> list[FakeStreamChunk]:
    """Create a stream that yields tool calls.

    Args:
        tool_calls: list of (name, arguments_json) tuples
        text: optional text content to include before tool calls
    """
    chunks = []
    if text:
        chunks.append(FakeStreamChunk(choices=[FakeStreamChoice(delta=FakeDelta(content=text))]))
    for idx, (name, args) in enumerate(tool_calls):
        chunks.append(
            FakeStreamChunk(
                choices=[
                    FakeStreamChoice(
                        delta=FakeDelta(
                            tool_calls=[
                                FakeToolCallDelta(
                                    index=idx,
                                    function=FakeFunctionDelta(name=name, arguments=args),
                                )
                            ]
                        )
                    )
                ]
            )
        )
    # Final chunk with finish_reason=tool_calls
    chunks.append(FakeStreamChunk(choices=[FakeStreamChoice(finish_reason="tool_calls")]))
    return chunks


class FakeCompletions:
    """Mimics client.chat.completions."""

    def __init__(self, stream_chunks: list[FakeStreamChunk]):
        self._chunks = stream_chunks
        self.last_kwargs: dict[str, Any] = {}

    def create(self, **kwargs) -> list[FakeStreamChunk]:
        self.last_kwargs = kwargs
        return iter(self._chunks)


class FakeChat:
    def __init__(self, completions: FakeCompletions):
        self.completions = completions


class FakeClient:
    """Mimics the OpenAI client."""

    def __init__(self, stream_chunks: list[FakeStreamChunk]):
        self.chat = FakeChat(FakeCompletions(stream_chunks))


def test_kimi_reasoning_content_blocks_are_not_text_chunks() -> None:
    """
    Kimi streams reasoning summaries as ``delta.content`` block lists before
    the assistant answer; the executor must not hand those lists to
    :class:`TextChunk` or append them to the final assistant response.
    """

    async def _t() -> None:
        """Drive DatabricksExecutor over a Kimi-shaped stream."""
        chunks = [
            FakeStreamChunk(
                choices=[
                    FakeStreamChoice(
                        delta=FakeDelta(
                            content=[
                                {
                                    "type": "reasoning",
                                    "summary": [{"type": "summary_text", "text": "Thinking"}],
                                }
                            ]
                        )
                    )
                ]
            ),
            FakeStreamChunk(choices=[FakeStreamChoice(delta=FakeDelta(content="Hello"))]),
            FakeStreamChunk(choices=[FakeStreamChoice(finish_reason="stop")]),
        ]
        executor = DatabricksExecutor(client=FakeClient(chunks))

        events = [
            e
            async for e in executor.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                config=ExecutorConfig(model="databricks-kimi-k2-6"),
            )
        ]

        text_events = [e for e in events if isinstance(e, TextChunk)]
        turn_events = [e for e in events if isinstance(e, TurnComplete)]
        assert [e.text for e in text_events] == ["Hello"]
        assert all(isinstance(e.text, str) for e in text_events)
        assert len(turn_events) == 1
        assert turn_events[0].response == "Hello"

    _run(_t())


def test_text_content_block_lists_are_collapsed_to_text_chunks() -> None:
    """
    Providers may stream assistant-visible text as content block lists; those
    recognized text blocks must still produce normal string
    :class:`TextChunk` events and the correct final response.
    """

    async def _t() -> None:
        """Drive DatabricksExecutor over text content block deltas."""
        chunks = [
            FakeStreamChunk(
                choices=[
                    FakeStreamChoice(
                        delta=FakeDelta(
                            content=[
                                {"type": "text", "text": "Hello"},
                                {"type": "output_text", "text": " world"},
                            ]
                        )
                    )
                ]
            ),
            FakeStreamChunk(choices=[FakeStreamChoice(finish_reason="stop")]),
        ]
        executor = DatabricksExecutor(client=FakeClient(chunks))

        events = [
            e
            async for e in executor.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                config=ExecutorConfig(model="block-list-model"),
            )
        ]

        text_events = [e for e in events if isinstance(e, TextChunk)]
        turn_events = [e for e in events if isinstance(e, TurnComplete)]
        assert [e.text for e in text_events] == ["Hello world"]
        assert len(turn_events) == 1
        assert turn_events[0].response == "Hello world"

    _run(_t())


# ---------------------------------------------------------------------------
# Tests: message and tool conversion helpers
# ---------------------------------------------------------------------------


class TestConvertTools(unittest.TestCase):
    def test_basic_tool(self):
        tools = [
            {
                "name": "sql",
                "description": "Run SQL",
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            }
        ]
        result = _convert_tools_to_openai(tools)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "function")
        self.assertEqual(result[0]["function"]["name"], "sql")
        self.assertIn("properties", result[0]["function"]["parameters"])

    def test_tool_without_parameters(self):
        tools = [{"name": "ping", "description": "Ping"}]
        result = _convert_tools_to_openai(tools)
        self.assertEqual(result[0]["function"]["parameters"], {"type": "object", "properties": {}})

    def test_preserves_required_args_in_async_tool_schema(self):
        tools = [
            {
                "name": "sys_call_async",
                "description": "Async call",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tool": {"type": "string"},
                        "args": {
                            "type": "object",
                            "default": {},
                            "properties": {
                                "example_key": {
                                    "anyOf": [{"type": "string"}],
                                },
                            },
                            "additionalProperties": {
                                "anyOf": [{"type": "string"}],
                            },
                        },
                    },
                    "required": ["tool", "args"],
                },
            }
        ]
        result = _convert_tools_to_openai(tools)
        self.assertEqual(
            result[0]["function"]["parameters"]["required"],
            ["tool", "args"],
        )
        self.assertIn(
            "example_key",
            result[0]["function"]["parameters"]["properties"]["args"]["properties"],
        )

    def test_preserves_required_args_in_session_send_schema(self):
        tools = [
            {
                "name": "sys_session_send",
                "description": "Session send",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tool": {"type": "string"},
                        "session": {"type": "string"},
                        "args": {"type": "object", "additionalProperties": True},
                    },
                    "required": ["tool", "session", "args"],
                },
            }
        ]
        result = _convert_tools_to_openai(tools)
        self.assertEqual(
            result[0]["function"]["parameters"]["required"],
            ["tool", "session", "args"],
        )

    def test_empty_tools(self):
        self.assertEqual(_convert_tools_to_openai([]), [])

    def test_invalid_tool_name_is_normalized_for_provider(self):
        tools = [{"name": "sys_runtime_execute", "description": "Run code"}]
        result = _convert_tools_to_openai(tools)
        self.assertEqual(result[0]["function"]["name"], "sys_runtime_execute")
        self.assertEqual(result[0]["function"]["description"], "Run code")


class TestConvertMessages(unittest.TestCase):
    def test_system_prompt(self):
        result = _convert_messages([], "You are helpful.")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["role"], "system")
        self.assertEqual(result[0]["content"], "You are helpful.")

    def test_user_and_assistant(self):
        msgs = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
        ]
        result = _convert_messages(msgs, "")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["role"], "user")
        self.assertEqual(result[1]["role"], "assistant")

    def test_tool_call_and_result_pair(self):
        msgs = [
            {"role": "user", "content": "Run a query"},
            {"role": "tool_call", "content": {"tool": "sql", "args": {"q": "SELECT 1"}}},
            {"role": "tool_result", "content": {"rows": [1]}},
        ]
        result = _convert_messages(msgs, "sys")
        # system + user + assistant(tool_calls) + tool
        self.assertEqual(len(result), 4)
        self.assertEqual(result[0]["role"], "system")
        self.assertEqual(result[1]["role"], "user")
        self.assertEqual(result[2]["role"], "assistant")

    def test_invalid_tool_name_is_normalized_in_history_replay(self):
        msgs = [
            {
                "role": "tool_call",
                "content": {"tool": "sys_runtime_execute", "args": {"code": "print(1)"}},
            },
            {"role": "tool_result", "content": {"stdout": "1\n"}},
        ]
        result = _convert_messages(msgs, "")
        self.assertEqual(result[0]["tool_calls"][0]["function"]["name"], "sys_runtime_execute")
        self.assertEqual(result[1]["role"], "tool")

    def test_orphan_tool_result(self):
        msgs = [{"role": "tool_result", "content": "some result"}]
        result = _convert_messages(msgs, "")
        self.assertEqual(len(result), 1)
        self.assertIn("tool result", result[0]["content"])

    def test_tool_call_content_as_string(self):
        """tool_call content might be a JSON string instead of dict."""
        msgs = [
            {
                "role": "tool_call",
                "content": json.dumps({"tool": "search", "args": {"q": "test"}}),
            },
            {"role": "tool_result", "content": "found it"},
        ]
        result = _convert_messages(msgs, "")
        self.assertEqual(result[0]["tool_calls"][0]["function"]["name"], "search")


# ---------------------------------------------------------------------------
# Tests: DatabricksExecutor with fake streaming client
# ---------------------------------------------------------------------------


class TestDatabricksExecutorTextResponse(unittest.TestCase):
    def test_simple_text_response(self):
        async def _t():
            chunks = _make_text_stream("Hello world!")
            executor = DatabricksExecutor(client=FakeClient(chunks))

            events = [
                e
                async for e in executor.run_turn(
                    messages=[{"role": "user", "content": "Hi"}],
                    tools=[],
                    system_prompt="Be nice.",
                    config=ExecutorConfig(model="test-model"),
                )
            ]

            # TextChunk + TurnComplete
            text_events = [e for e in events if isinstance(e, TextChunk)]
            turn_events = [e for e in events if isinstance(e, TurnComplete)]
            self.assertEqual(len(text_events), 1)
            self.assertEqual(text_events[0].text, "Hello world!")
            self.assertEqual(len(turn_events), 1)
            self.assertEqual(turn_events[0].response, "Hello world!")

        _run(_t())

    def test_empty_content(self):
        async def _t():
            chunks = _make_text_stream("")
            executor = DatabricksExecutor(client=FakeClient(chunks))
            events = [e async for e in executor.run_turn([], [], "")]
            turn_events = [e for e in events if isinstance(e, TurnComplete)]
            self.assertEqual(len(turn_events), 1)
            self.assertEqual(turn_events[0].response, "")

        _run(_t())


class TestDatabricksExecutorToolCalls(unittest.TestCase):
    def test_single_tool_call(self):
        async def _t():
            chunks = _make_tool_call_stream([("sql_query", '{"query": "SELECT 1"}')])
            executor = DatabricksExecutor(client=FakeClient(chunks))
            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "query"}],
                    [{"name": "sql_query", "description": "Run SQL"}],
                    "sys",
                )
            ]
            tool_events = [e for e in events if isinstance(e, ToolCallRequest)]
            self.assertEqual(len(tool_events), 1)
            self.assertEqual(tool_events[0].name, "sql_query")
            self.assertEqual(tool_events[0].args["query"], "SELECT 1")

        _run(_t())

    def test_multiple_tool_calls(self):
        async def _t():
            chunks = _make_tool_call_stream(
                [
                    ("tool_a", '{"x": 1}'),
                    ("tool_b", '{"y": 2}'),
                ]
            )
            executor = DatabricksExecutor(client=FakeClient(chunks))
            events = [e async for e in executor.run_turn([], [], "")]
            tool_events = [e for e in events if isinstance(e, ToolCallRequest)]
            self.assertEqual(len(tool_events), 2)
            self.assertEqual(tool_events[0].name, "tool_a")
            self.assertEqual(tool_events[1].name, "tool_b")

        _run(_t())

    def test_tool_call_with_text(self):
        """Model returns both text and tool calls."""

        async def _t():
            chunks = _make_tool_call_stream(
                [("search", "{}")],
                text="Let me search for that.",
            )
            executor = DatabricksExecutor(client=FakeClient(chunks))
            events = [e async for e in executor.run_turn([], [], "")]
            names = [type(e).__name__ for e in events]
            self.assertIn("ToolCallRequest", names)
            self.assertIn("TextChunk", names)
            self.assertNotIn("TurnComplete", names)

        _run(_t())

    def test_malformed_arguments(self):
        """If arguments aren't valid JSON, put them in a 'raw' key."""

        async def _t():
            chunks = _make_tool_call_stream([("t", "not json")])
            executor = DatabricksExecutor(client=FakeClient(chunks))
            events = [e async for e in executor.run_turn([], [], "")]
            tool_events = [e for e in events if isinstance(e, ToolCallRequest)]
            self.assertEqual(len(tool_events), 1)
            self.assertEqual(tool_events[0].args["raw"], "not json")

        _run(_t())


class TestDatabricksExecutorErrors(unittest.TestCase):
    def test_empty_stream(self):
        """Stream with no chunks (no finish_reason, no content, no tool calls) is
        a truncated turn that died mid-stream, so it surfaces an ExecutorError
        rather than a silent empty TurnComplete (#1118)."""

        async def _t():
            executor = DatabricksExecutor(client=FakeClient([]))
            events = [e async for e in executor.run_turn([], [], "")]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertEqual(events[0].message, "Stream ended without finish_reason")

        _run(_t())

    def test_api_exception(self):
        async def _t():
            class ExplodingClient:
                class chat:
                    class completions:
                        @staticmethod
                        def create(**kwargs):
                            raise RuntimeError("API down")

            executor = DatabricksExecutor(client=ExplodingClient())
            events = [e async for e in executor.run_turn([], [], "")]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("API down", events[0].message)

        _run(_t())


class TestDatabricksExecutorConfig(unittest.TestCase):
    def test_passes_model_and_params(self):
        """Verify the executor passes model, temperature, max_tokens to the API."""

        async def _t():
            chunks = _make_text_stream("ok")
            client = FakeClient(chunks)
            executor = DatabricksExecutor(client=client)

            config = ExecutorConfig(
                model="claude-sonnet-4",
                temperature=0.7,
                max_tokens=2048,
            )
            [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "Hi"}],
                    [],
                    "system prompt",
                    config=config,
                )
            ]

            kwargs = client.chat.completions.last_kwargs
            self.assertEqual(kwargs["model"], "claude-sonnet-4")
            self.assertEqual(kwargs["temperature"], 0.7)
            self.assertEqual(kwargs["max_tokens"], 2048)
            self.assertTrue(kwargs["stream"])

        _run(_t())

    def test_default_model(self):
        """Catalog default resolution does not block the event-loop thread."""

        async def _t():
            chunks = _make_text_stream("ok")
            client = FakeClient(chunks)
            executor = DatabricksExecutor(client=client)
            event_loop_thread = threading.get_ident()

            def _resolve_model(provider_name: str, *, family: str) -> SimpleNamespace:
                self.assertNotEqual(threading.get_ident(), event_loop_thread)
                self.assertEqual((provider_name, family), ("databricks", "claude"))
                return SimpleNamespace(model_id="catalog-databricks-claude-default")

            with patch(
                "omnigent.models.model_catalog.resolve_catalog_model",
                side_effect=_resolve_model,
            ):
                [e async for e in executor.run_turn([], [], "", config=ExecutorConfig())]
            self.assertEqual(
                client.chat.completions.last_kwargs["model"],
                "catalog-databricks-claude-default",
            )

        _run(_t())

    def test_tools_passed_in_openai_format(self):
        async def _t():
            chunks = _make_text_stream("ok")
            client = FakeClient(chunks)
            executor = DatabricksExecutor(client=client)

            tools = [
                {
                    "name": "sql",
                    "description": "Run SQL",
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
            [e async for e in executor.run_turn([], tools, "")]

            passed_tools = client.chat.completions.last_kwargs["tools"]
            self.assertEqual(len(passed_tools), 1)
            self.assertEqual(passed_tools[0]["type"], "function")
            self.assertEqual(passed_tools[0]["function"]["name"], "sql")

        _run(_t())


class TestDatabricksExecutorMultiTurn(unittest.TestCase):
    """Test a realistic multi-turn scenario: user asks -> tool call -> tool result -> response."""

    def test_tool_call_then_response(self):
        async def _t():
            # Turn 1: model wants to call a tool
            chunks1 = _make_tool_call_stream([("search", '{"q": "test"}')])
            client1 = FakeClient(chunks1)
            executor = DatabricksExecutor(client=client1)

            events1 = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "search for test"}],
                    [{"name": "search", "description": "Search"}],
                    "sys",
                )
            ]
            tool_events = [e for e in events1 if isinstance(e, ToolCallRequest)]
            self.assertEqual(len(tool_events), 1)
            self.assertEqual(tool_events[0].name, "search")

            # Turn 2: after tool result, model gives final answer
            chunks2 = _make_text_stream("Found 3 results.")
            executor._client = FakeClient(chunks2)
            events2 = [
                e
                async for e in executor.run_turn(
                    [
                        {"role": "user", "content": "search for test"},
                        {
                            "role": "tool_call",
                            "content": {"tool": "search", "args": {"q": "test"}},
                        },
                        {"role": "tool_result", "content": {"results": ["a", "b", "c"]}},
                    ],
                    [{"name": "search", "description": "Search"}],
                    "sys",
                )
            ]
            turn_events = [e for e in events2 if isinstance(e, TurnComplete)]
            self.assertEqual(len(turn_events), 1)
            self.assertEqual(turn_events[0].response, "Found 3 results.")

        _run(_t())

    def test_interrupt_session_closes_active_stream(self):
        class ClosableStream:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        async def _t():
            executor = DatabricksExecutor(client=FakeClient([]))
            state = executor._get_or_create_session_state("s1")
            state.active_stream = ClosableStream()

            interrupted = await executor.interrupt_session("s1")

            self.assertTrue(interrupted)
            self.assertTrue(state.interrupt_requested)
            self.assertTrue(state.active_stream.closed)

        _run(_t())


# ---------------------------------------------------------------------------
# Credential resolution (_read_databrickscfg) — function-based pytest tests.
#
# These exercise the OAuth bug fix: _read_databrickscfg now delegates to the
# databricks-sdk so OAuth profiles (auth_type: databricks-cli) return a fresh
# minted bearer instead of the stale ``token`` field in ~/.databrickscfg.
# ---------------------------------------------------------------------------

# Imports below are intentionally at the bottom because the pytest-based section
# is appended to the pre-existing unittest module above.
import textwrap  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

import pytest  # noqa: E402

from omnigent.inner.databricks_executor import (  # noqa: E402
    DatabricksAuthError,
    _DatabricksBearerAuth,
    _read_databrickscfg,
    _read_databrickscfg_file_fallback,
    _read_databrickscfg_host,
    databrickscfg_workspace_id_for_host,
    databrickscfg_workspace_id_for_profile,
)

_AUTH_ENV_VARS: tuple[str, ...] = (
    "DATABRICKS_HOST",
    "DATABRICKS_TOKEN",
    "DATABRICKS_CONFIG_PROFILE",
    "DATABRICKS_CONFIG_FILE",
    "DATABRICKS_CLIENT_ID",
    "DATABRICKS_CLIENT_SECRET",
    "DATABRICKS_AUTH_TYPE",
)


@pytest.fixture
def clean_databricks_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Clear every DATABRICKS_* env var that affects credential resolution.

    The agent harness that runs these tests may have e.g. ``DATABRICKS_TOKEN``
    exported for the coding agent itself — which would override profile-based
    resolution in the SDK and confuse these tests.
    """
    for var in _AUTH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _raise_offline_host_metadata(host: str) -> None:
    """Stand-in for ``databricks.sdk.config.get_host_metadata`` that fails fast.

    :param host: Workspace URL the SDK would have probed,
        e.g. ``"https://example.cloud.databricks.com"``.
    :raises ConnectionError: Always — simulates an unreachable host without
        the SDK's network retry loop.
    """
    raise ConnectionError(f"offline test stub: refusing to probe {host}")


@pytest.fixture
def pat_only_cfg(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> _Path:
    """
    Materialize a temp ``.databrickscfg`` containing a single PAT profile
    and point the SDK at it via ``DATABRICKS_CONFIG_FILE``.

    A PAT profile makes the SDK's ``authenticate()`` return the token
    verbatim without any OAuth exchange. The host is a placeholder, so the
    SDK's ``Config.__init__`` host-metadata probe (a real HTTP GET against
    ``/.well-known/databricks-config``, with retries) is stubbed to fail
    fast — ``_resolve_host_metadata`` logs and falls back to the explicit
    config, which is exactly the offline behavior these tests need.
    """
    monkeypatch.setattr(
        "databricks.sdk.config.get_host_metadata",
        _raise_offline_host_metadata,
        raising=False,
    )
    contents = textwrap.dedent(
        """
        [pat-profile]
        host = https://example.cloud.databricks.com
        token = dapi-fake-pat-token-for-unit-test
        """
    ).lstrip()
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(contents)
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    return cfg_path


def test_read_databrickscfg_pat_profile_returns_token_verbatim(
    pat_only_cfg: _Path,
) -> None:
    """
    For a plain ``auth_type=pat`` profile, the SDK should return the PAT
    from the file verbatim (no OAuth exchange, no token rewriting). This
    confirms we haven't regressed the common PAT-user path.
    """
    creds = _read_databrickscfg("pat-profile")

    assert creds is not None
    assert creds.host == "https://example.cloud.databricks.com"
    assert creds.token == "dapi-fake-pat-token-for-unit-test"


@pytest.mark.parametrize("reader", [_read_databrickscfg, _read_databrickscfg_file_fallback])
@pytest.mark.parametrize(
    "contents",
    [
        "token = private-malformed-secret\n",
        "[broken]\nhost = https://workspace.example\nprivate-malformed-secret\n",
        "[broken]\nhost = https://workspace.example\nhost = private-malformed-secret\n",
    ],
)
def test_ambient_credential_probe_handles_malformed_profile(
    tmp_path, monkeypatch, clean_databricks_env, caplog, reader, contents
):
    profile = tmp_path / "databrickscfg"
    profile.write_text(contents)
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(profile))

    assert reader("broken") is None
    assert "private-malformed-secret" not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


def test_read_databrickscfg_missing_profile_falls_back_to_file_reader(
    pat_only_cfg: _Path,
) -> None:
    """
    Requesting a profile that doesn't exist makes Config raise ValueError;
    the wrapper catches that and falls through to the legacy file reader.

    The legacy reader's documented resolution order is: explicit profile
    -> DATABRICKS_CONFIG_PROFILE env -> DEFAULT section -> first section
    with both host+token. So on a config file that contains only
    ``pat-profile``, an unknown requested profile falls through to
    "first section" — i.e. we recover PAT credentials.
    """
    creds = _read_databrickscfg("no-such-profile-xyz")

    assert creds is not None
    assert creds.host == "https://example.cloud.databricks.com"
    assert creds.token == "dapi-fake-pat-token-for-unit-test"


def test_read_databrickscfg_empty_config_file_returns_none(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    With a config file that exists but contains no valid profiles, both
    the SDK path and the file fallback should resolve to ``None``.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text("# empty\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    assert _read_databrickscfg("missing-profile") is None


def test_read_databrickscfg_host_reads_oauth_profile_without_token(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    Host-only resolution supports Databricks CLI OAuth profile sections.

    Native Codex does not need a static token at startup: it only needs the
    workspace host to build the Codex provider base URL, then Codex's
    ``auth.command`` calls ``databricks auth token --profile`` for live bearer
    refresh. A default install without ``databricks-sdk`` must therefore still
    accept a present ``auth_type=databricks-cli`` section with no ``token``.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [oauth-profile]
        host = https://oauth-host.example.com
        auth_type = databricks-cli
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    assert _read_databrickscfg_host("oauth-profile") == "https://oauth-host.example.com"


def test_read_databrickscfg_host_missing_named_profile_does_not_fallback(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """An explicit missing profile must not borrow a different profile's host."""
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [other-profile]
        host = https://other.example.com
        auth_type = databricks-cli
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    assert _read_databrickscfg_host("missing-profile") is None


def test_databricks_gateway_host_ignores_env_override_for_explicit_profile(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """An explicit profile's gateway host must match its ``--profile`` token.

    ``databricks auth token --profile P`` mints a bearer for P's own workspace
    and ignores ``DATABRICKS_HOST``. If the gateway base URL were resolved via
    the SDK (which lets ``DATABRICKS_HOST`` override the profile host), the base
    URL and the token would target different workspaces and the gateway rejects
    the token. So the host must come from the profile section directly.
    """
    from omnigent.inner.databricks_executor import _databricks_gateway_host

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [oss]
        host = https://profile-workspace.cloud.databricks.com
        auth_type = databricks-cli
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("DATABRICKS_HOST", "https://other-workspace.cloud.databricks.com")

    assert _databricks_gateway_host("oss") == "https://profile-workspace.cloud.databricks.com"


def test_databricks_gateway_host_missing_profile_falls_back_to_ambient(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """A profile absent from the file falls back to the ambient/env chain.

    Mirrors a spec authored with ``profile: P`` that now runs on a Databricks
    App container with no matching section: there is no profile-pinned token to
    diverge from, so ambient ``DATABRICKS_HOST`` is the right host.
    """
    from omnigent.inner.databricks_executor import _databricks_gateway_host

    # Stub the SDK's host-metadata probe (a real HTTP GET with retries) so the
    # ambient-credential resolution stays offline and fast.
    monkeypatch.setattr(
        "databricks.sdk.config.get_host_metadata",
        _raise_offline_host_metadata,
        raising=False,
    )
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text("# no matching profile\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("DATABRICKS_HOST", "https://ambient-workspace.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_TOKEN", "dapi-ambient-token")

    assert _databricks_gateway_host("missing-profile") == (
        "https://ambient-workspace.cloud.databricks.com"
    )


def test_codex_executor_gateway_uses_host_only_oauth_profile(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    Wrapped Codex shares the native Codex host-only Databricks profile path.

    This covers default installs where the runner can read a
    ``databricks-cli`` profile's host but cannot mint a bearer snapshot at
    construction time.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [oauth-profile]
        host = https://oauth-host.example.com
        auth_type = databricks-cli
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    from omnigent.inner.codex_executor import CodexExecutor

    executor = CodexExecutor(
        codex_path=sys.executable,
        gateway=True,
        databricks_profile="oauth-profile",
    )

    overrides = "\n".join(executor._codex_config_overrides)
    assert "https://oauth-host.example.com/ai-gateway/codex/v1" in overrides
    assert 'databricks auth token --profile \\"oauth-profile\\"' in overrides


def test_read_databrickscfg_no_config_file_returns_none(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    When ``~/.databrickscfg`` is absent and no env auth is set, both the
    SDK path and the file fallback should return ``None``.
    """
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "does-not-exist"))

    assert _read_databrickscfg("DEFAULT") is None


def test_file_fallback_reads_token_field_directly(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    The legacy fallback intentionally reads the ``token`` field as-is
    (that is the pre-fix behavior we preserve for exotic setups where
    the SDK's Config init raises). Confirm the fallback still works.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [p]
        host = https://legacy-host.example.com
        token = legacy-pat-value
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    creds = _read_databrickscfg_file_fallback("p")

    assert creds is not None
    assert creds.host == "https://legacy-host.example.com"
    assert creds.token == "legacy-pat-value"


def test_read_databrickscfg_falls_back_when_sdk_raises(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    Verify the SDK-failure path: if ``databricks.sdk.config.Config`` raises
    ``ValueError`` during construction, the wrapper silently falls through
    to the file reader so plain PAT setups still work.

    We simulate this by stubbing the SDK's ``Config`` with a tiny real
    class that unconditionally raises on init — no MagicMock.
    """

    class _AlwaysFailsConfig:
        """
        Test double for ``databricks.sdk.config.Config`` that always
        raises ValueError — emulates an exotic setup the SDK can't parse.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise ValueError("simulated SDK resolution failure")

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [fallback-profile]
        host = https://fallback-host.example.com
        token = fallback-pat-value
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    monkeypatch.setattr(_sdk_config_mod, "Config", _AlwaysFailsConfig)

    creds = _read_databrickscfg("fallback-profile")

    assert creds is not None
    assert creds.host == "https://fallback-host.example.com"
    assert creds.token == "fallback-pat-value"


def test_read_databrickscfg_missing_profile_uses_ambient_credentials(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    When a named profile is given but ``Config(profile=...)`` fails, the
    wrapper tries the ambient credential chain (``Config()`` with no args)
    before falling back to the file reader.

    This covers the Databricks App deployment case: the spec was authored
    locally with ``profile: my-profile`` but runs on an App container that
    has no ``~/.databrickscfg`` — the App container supplies credentials
    via environment variables instead.
    """

    class _AmbientOnlyConfig:
        """
        Test double for ``databricks.sdk.config.Config``.

        Raises ``ValueError`` when called with a profile (simulating a
        missing named profile), but succeeds when called with no args
        (simulating ambient env-var credentials).
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if kwargs.get("profile") is not None:
                raise ValueError("simulated missing profile")
            # Ambient path — expose host and a Bearer token.
            self.host = "https://ambient.example.com"

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer ambient-bearer-token"}

    monkeypatch.setattr(_sdk_config_mod, "Config", _AmbientOnlyConfig)
    monkeypatch.setenv("DATABRICKS_HOST", "https://ambient.example.com")

    creds = _read_databrickscfg("no-such-profile-xyz")

    # Ambient credentials resolved — the App-server fallback path works.
    # If this is None, the ambient Config() branch was not reached.
    assert creds is not None
    # Host must come from the ambient Config, not the file reader.
    assert creds.host == "https://ambient.example.com", (
        "Expected host from ambient Config(); got a different value, which "
        "suggests the file-reader fallback ran instead of the ambient path."
    )
    # Token must be the bearer stripped of the 'Bearer ' prefix.
    assert creds.token == "ambient-bearer-token", (
        "Expected token from ambient Config.authenticate(); a different value "
        "means the ambient credentials were not used."
    )


def test_read_databrickscfg_missing_profile_ambient_also_fails_uses_file_fallback(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    When both ``Config(profile=...)`` and ``Config()`` (ambient) raise
    ``ValueError``, the wrapper falls through to the legacy file reader.

    This is the two-step failure path: named profile absent AND no ambient
    credentials in the environment — the file reader is the last resort.
    """

    class _ProfileFailsThenAmbientFails:
        """
        Test double for ``databricks.sdk.config.Config`` that raises
        ``ValueError`` unconditionally — emulates a machine with neither
        a matching named profile nor ambient env-var credentials.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise ValueError("simulated: no profile, no ambient credentials")

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            """
        [some-profile]
        host = https://file-fallback.example.com
        token = file-fallback-token
        """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    monkeypatch.setattr(_sdk_config_mod, "Config", _ProfileFailsThenAmbientFails)

    creds = _read_databrickscfg("no-such-profile-xyz")

    # File reader ran as the last resort after both SDK paths failed.
    # If None, the file reader itself failed — check DATABRICKS_CONFIG_FILE.
    assert creds is not None
    # Host must come from the file reader, not any SDK path.
    assert creds.host == "https://file-fallback.example.com", (
        "Expected host from file-reader fallback; a different value means "
        "the SDK path resolved unexpectedly."
    )
    assert creds.token == "file-fallback-token", (
        "Expected token from file-reader fallback; a different value means "
        "the SDK path resolved unexpectedly."
    )


def test_read_databrickscfg_missing_profile_service_principal_via_ambient(
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    Service principal (M2M) credentials supplied via environment variables
    (``DATABRICKS_HOST`` + ``DATABRICKS_CLIENT_ID`` + ``DATABRICKS_CLIENT_SECRET``)
    are resolved through the ambient ``Config()`` fallback when the named
    profile is absent.

    The Databricks SDK's ``Config()`` natively handles client-credential env
    vars, so no explicit SP handling is needed in ``_read_databrickscfg``.
    This test confirms the ambient path reaches a ``Config()`` call with no
    profile — the same call the SDK uses to pick up those env vars.
    """

    class _SPAmbientConfig:
        """
        Test double for ``databricks.sdk.config.Config``.

        Raises ``ValueError`` when called with a named profile (simulating a
        missing profile), succeeds when called with no args — as the SDK would
        do when ``DATABRICKS_HOST`` / ``DATABRICKS_CLIENT_ID`` /
        ``DATABRICKS_CLIENT_SECRET`` env vars are set.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if kwargs.get("profile") is not None:
                raise ValueError("simulated: named profile not found")
            # Ambient path — service principal resolved host + M2M token.
            self.host = "https://sp-workspace.example.com"

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer sp-m2m-access-token"}

    monkeypatch.setattr(_sdk_config_mod, "Config", _SPAmbientConfig)
    monkeypatch.setenv("DATABRICKS_HOST", "https://sp-workspace.example.com")

    creds = _read_databrickscfg("missing-named-profile")

    assert creds is not None, (
        "Expected service-principal credentials via ambient Config(); got None. "
        "The ambient fallback for a missing named profile did not run."
    )
    assert creds.host == "https://sp-workspace.example.com", (
        f"Expected SP workspace host; got {creds.host!r}."
    )
    assert creds.token == "sp-m2m-access-token", f"Expected M2M bearer token; got {creds.token!r}."


def test_no_ambient_databricks_source_skips_the_sdk(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """With no config file and no ``DATABRICKS_*`` variable, the SDK is never consulted.

    A host without Databricks credentials would otherwise pay the SDK's
    import on its way to the server for a lookup that cannot succeed.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError, _resolve_databricks_auth

    for name in [name for name in os.environ if name.startswith("DATABRICKS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))

    def _unexpected_config(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the SDK was consulted with nothing to resolve")

    monkeypatch.setattr(_sdk_config_mod, "Config", _unexpected_config)
    real_import = builtins.__import__

    def _import_without_the_sdk(name: str, *args: Any, **kwargs: Any) -> Any:
        # The import is the cost being avoided, so it must not even be attempted.
        if name.startswith("databricks.sdk"):
            raise AssertionError(f"{name} was imported with nothing to resolve")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import_without_the_sdk)

    assert _read_databrickscfg(None) is None
    assert _read_databrickscfg("dev") is None
    with pytest.raises(DatabricksAuthError, match="databricks auth login -p dev"):
        _resolve_databricks_auth("dev")


def test_a_databricks_config_file_alone_consults_the_sdk(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """An existing config file is enough for the SDK to be asked, even with no variables set."""
    for name in [name for name in os.environ if name.startswith("DATABRICKS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".databrickscfg").write_text("[DEFAULT]\n")

    class _Config:
        host = "https://file.example.com"

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer from-file"}

    monkeypatch.setattr(_sdk_config_mod, "Config", _Config)

    creds = _read_databrickscfg(None)

    assert creds is not None
    assert creds.token == "from-file"


@pytest.mark.parametrize(
    "serving_env",
    [
        {"IS_IN_DB_MODEL_SERVING_ENV": "true"},
        {"IS_IN_DATABRICKS_MODEL_SERVING_ENV": "true"},
        {"DB_MODEL_SERVING_HOST_URL": "https://serving.example.com"},
    ],
)
def test_model_serving_environment_alone_consults_the_sdk(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
    serving_env: dict[str, str],
) -> None:
    """Model Serving credentials come with no config file and no ``DATABRICKS_*`` variable."""
    from omnigent.inner.databricks_executor import _resolve_databricks_auth

    for name in [name for name in os.environ if name.startswith("DATABRICKS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, value in serving_env.items():
        monkeypatch.setenv(name, value)

    class _Config:
        host = "https://serving.example.com"

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer from-serving"}

    monkeypatch.setattr(_sdk_config_mod, "Config", _Config)

    creds = _read_databrickscfg(None)
    assert creds is not None
    assert creds.token == "from-serving"
    _auth, resolved_host = _resolve_databricks_auth(None)
    assert resolved_host == "https://serving.example.com"


def test_read_databrickscfg_oauth_profile_returns_fresh_bearer(
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """
    The core regression guard. For an OAuth profile
    (``auth_type: databricks-cli``), the returned token MUST be a freshly
    minted JWT, NOT the stale ``token`` field sitting in the config file.

    The test stubs the SDK's ``Config`` with a small real class so the
    assertion is deterministic and never depends on the developer or CI
    machine's real ``~/.databrickscfg``.
    """
    stale_field = "dapi-stale-config-token-fixture"
    fresh_bearer = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvYXV0aCJ9.signature"
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        textwrap.dedent(
            f"""
            [oauth-profile]
            host = https://oauth-workspace.example.com
            auth_type = databricks-cli
            token = {stale_field}
            """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    class _OAuthConfig:
        """
        Test double for ``databricks.sdk.config.Config``.

        It emulates SDK OAuth resolution: the config file may contain a stale
        PAT-shaped token field, but ``authenticate()`` returns the fresh
        bearer that ``_read_databrickscfg`` must use.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            assert kwargs.get("profile") == "oauth-profile"
            self.host = "https://oauth-workspace.example.com"

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {fresh_bearer}"}

    monkeypatch.setattr(_sdk_config_mod, "Config", _OAuthConfig)

    creds = _read_databrickscfg("oauth-profile")

    assert creds is not None, "OAuth profile should resolve credentials"
    assert creds.host == "https://oauth-workspace.example.com"
    # OAuth access tokens are JWTs (header.payload.signature) — far longer
    # than a 36-char PAT and they start with "eyJ" (base64 of '{"alg":...').
    assert creds.token == fresh_bearer
    assert creds.token != stale_field, (
        "OAuth profile returned the stale PAT from the file — the fix is "
        "not actually exchanging credentials via the SDK."
    )


def test_resolve_databricks_auth_returns_bearer_auth_and_host(
    monkeypatch,
):
    """``_resolve_databricks_auth`` returns an httpx Auth + host.

    Verifies that the helper creates a ``_DatabricksBearerAuth``
    instance backed by the SDK Config and returns the workspace
    host URL.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _resolve_databricks_auth,
    )

    class _FakeConfig:
        host = "https://example.cloud.databricks.com"
        profile = "dev"

        def authenticate(self):
            return {"Authorization": "Bearer fresh-tok"}

    monkeypatch.setattr(_sdk_config_mod, "Config", lambda **_kw: _FakeConfig())
    monkeypatch.setenv("DATABRICKS_HOST", "https://ambient.example.com")

    auth, host = _resolve_databricks_auth("dev")
    assert isinstance(auth, _DatabricksBearerAuth)
    assert host == "https://example.cloud.databricks.com"


def test_resolve_databricks_auth_invalid_profile_raises_clear_error(
    monkeypatch,
):
    """``_resolve_databricks_auth`` raises ``DatabricksAuthError``
    with an actionable message when the profile is not authenticated.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    import pytest

    import omnigent.inner.databricks_executor as db_exec
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _resolve_databricks_auth,
    )

    def _failing_config(**_kw):
        raise ValueError("no credentials")

    monkeypatch.setattr(_sdk_config_mod, "Config", _failing_config)
    monkeypatch.setattr(db_exec, "_read_databrickscfg", lambda _p: None)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    with pytest.raises(DatabricksAuthError, match="databricks auth login -p dogfood"):
        _resolve_databricks_auth("dogfood")


def test_resolve_databricks_auth_env_profile_falls_back_to_ambient_with_warning(
    monkeypatch,
    caplog,
):
    """``_resolve_databricks_auth`` falls back to ambient when the profile
    came from DATABRICKS_CONFIG_PROFILE (not an explicit argument).

    When ``profile=None`` and ``DATABRICKS_CONFIG_PROFILE`` names a profile
    that cannot be resolved, the function falls back to the ambient credential
    chain and logs a warning.  This covers CI environments that provide OIDC
    tokens via env vars but don't have a matching profile in
    ``~/.databrickscfg``.

    The fallback must NOT fire when the profile was passed explicitly — that
    case must fail loud (see
    ``test_resolve_databricks_auth_invalid_profile_raises_clear_error``).

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log-capture fixture.
    """
    import logging

    import omnigent.inner.databricks_executor as db_exec
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _resolve_databricks_auth,
    )

    def _config_factory(**kw):
        if kw.get("profile") is not None:
            raise ValueError("simulated: profile not found in ~/.databrickscfg")

        class _AmbientConfig:
            host = "https://example.cloud.databricks.com"

            def authenticate(self):
                return {"Authorization": "Bearer oidc-tok"}

        return _AmbientConfig()

    monkeypatch.setattr(_sdk_config_mod, "Config", _config_factory)
    monkeypatch.setattr(db_exec, "_read_databrickscfg", lambda _p: None)
    # Profile comes from env var, not an explicit argument.
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "missing-profile")

    with caplog.at_level(logging.WARNING, logger="omnigent.inner.databricks_executor"):
        auth, host = _resolve_databricks_auth()  # profile=None — uses env var

    assert isinstance(auth, _DatabricksBearerAuth), (
        "Expected a _DatabricksBearerAuth from the ambient Config() fallback; "
        "the ambient path was not reached."
    )
    assert host == "https://example.cloud.databricks.com", (
        f"Expected ambient workspace host, got {host!r}"
    )
    # The fallback must be logged — it must not be silent.
    warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("missing-profile" in m and "ambient" in m for m in warning_messages), (
        f"Expected a warning mentioning the profile name and 'ambient', got: {warning_messages!r}"
    )


def test_resolve_databricks_auth_explicit_profile_not_found_raises(
    monkeypatch,
):
    """Explicit profile failures raise ``DatabricksAuthError``, no ambient fallback.

    When the user explicitly passes ``--profile dev`` and the profile cannot
    be resolved, ``_resolve_databricks_auth`` must raise ``DatabricksAuthError``
    immediately — NOT silently fall back to a different workspace.  This
    upholds the "Fail loud" design principle.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    import pytest

    import omnigent.inner.databricks_executor as db_exec
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _resolve_databricks_auth,
    )

    call_log: list[dict] = []

    def _config_factory(**kw):
        call_log.append(kw)
        raise ValueError("simulated: profile not found in ~/.databrickscfg")

    monkeypatch.setattr(_sdk_config_mod, "Config", _config_factory)
    monkeypatch.setattr(db_exec, "_read_databrickscfg", lambda _p: None)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setenv("DATABRICKS_HOST", "https://ambient.example.com")

    with pytest.raises(DatabricksAuthError, match="databricks auth login -p dev"):
        _resolve_databricks_auth("dev")

    # Ambient Config() must NOT be called — no fallback for explicit profiles.
    # If Config() were called with no args, call_log would have a second entry.
    assert len(call_log) == 1, (
        f"Expected exactly one Config() call (the explicit profile), "
        f"got {len(call_log)}: {call_log!r}. "
        f"The ambient fallback fired for an explicit profile — violates Fail Loud."
    )


def test_bearer_auth_injects_fresh_token_per_request():
    """``_DatabricksBearerAuth`` calls ``Config.authenticate()`` per request.

    Verifies that a fresh token is injected into each HTTP request,
    and that different calls can return different tokens (simulating
    OAuth refresh).
    """
    import httpx

    from omnigent.inner.databricks_executor import _DatabricksBearerAuth

    call_count = 0

    class _RotatingConfig:
        def authenticate(self):
            nonlocal call_count
            call_count += 1
            return {"Authorization": f"Bearer tok-{call_count}"}

    auth = _DatabricksBearerAuth(_RotatingConfig(), profile_name="dev")

    request1 = httpx.Request("GET", "https://example.com/v1/chat")
    gen1 = auth.auth_flow(request1)
    next(gen1)
    assert request1.headers["Authorization"] == "Bearer tok-1"

    request2 = httpx.Request("GET", "https://example.com/v1/chat")
    gen2 = auth.auth_flow(request2)
    next(gen2)
    assert request2.headers["Authorization"] == "Bearer tok-2"

    assert call_count == 2


def test_bearer_auth_raises_on_expired_refresh_token():
    """``_DatabricksBearerAuth`` wraps SDK failures as ``DatabricksAuthError``.

    When the underlying ``Config.authenticate()`` fails (e.g. the OAuth
    refresh token expired), the auth flow raises ``DatabricksAuthError``
    with an actionable error message.
    """
    import httpx
    import pytest

    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _DatabricksBearerAuth,
    )

    class _DeadConfig:
        def authenticate(self):
            raise ValueError("token expired")

    auth = _DatabricksBearerAuth(_DeadConfig(), profile_name="dogfood")
    request = httpx.Request("GET", "https://example.com/v1/chat")

    with pytest.raises(DatabricksAuthError, match="databricks auth login -p dogfood"):
        gen = auth.auth_flow(request)
        next(gen)


@pytest.mark.parametrize("credentials_available", [True, False])
async def test_bearer_auth_keeps_async_requests_responsive(credentials_available):
    """A credential lookup can wait while the HTTP client's loop keeps running."""
    import httpx

    from omnigent.inner.databricks_executor import DatabricksAuthError, _DatabricksBearerAuth
    from tests.budgets import budget

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    released = []

    class WaitingConfig:
        def authenticate(self):
            loop.call_soon_threadsafe(started.set)
            released.append(release.wait(timeout=budget(3)))
            if not credentials_available:
                raise ValueError("credentials unavailable")
            return {"Authorization": "Bearer refreshed"}

    async with httpx.AsyncClient(
        auth=_DatabricksBearerAuth(WaitingConfig(), profile_name="dev"),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=request.headers["Authorization"])
        ),
    ) as client:
        request = asyncio.create_task(client.get("https://example.invalid"))
        try:
            await asyncio.wait_for(started.wait(), timeout=budget(2))
            assert not request.done()
        finally:
            release.set()
            if credentials_available:
                response = await request
                assert response.text == "Bearer refreshed"
            else:
                with pytest.raises(DatabricksAuthError, match="databricks auth login -p dev"):
                    await request
    assert released == [True]


def test_claude_sdk_executor_reuses_api_key_helper_between_turns(
    monkeypatch,
):
    """ClaudeSDKExecutor leaves refresh cadence to Claude Code.

    The Claude CLI subprocess should not receive a static
    ``ANTHROPIC_AUTH_TOKEN``. It receives an apiKeyHelper command
    that Claude Code can re-run while a long turn is in flight.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """

    call_count = 0

    def _counting_resolve(
        profile=None,
        *,
        host_override=None,
        base_url_override=None,
        auth_command_override=None,
        auth_refresh_interval_ms=None,
    ):
        """Return a distinct helper command if a turn tries to refresh.

        :param profile: Databricks profile name.
        :param host_override: Optional ucode workspace host.
        :param base_url_override: Optional ucode gateway base URL.
        :param auth_command_override: Optional ucode auth command.
        :param auth_refresh_interval_ms: Optional ucode refresh cadence.
        :returns: Fake Claude Databricks env payload.
        """
        nonlocal call_count
        call_count += 1
        return {
            "ANTHROPIC_BASE_URL": "https://host/ai-gateway/anthropic",
            "OMNIGENT_CLAUDE_API_KEY_HELPER": f"helper-{call_count}",
            "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        }

    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor._resolve_gateway_env",
        _counting_resolve,
    )

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    # Construct with initial env.
    executor = ClaudeSDKExecutor.__new__(ClaudeSDKExecutor)
    executor._gateway = True
    executor._databricks_profile = "oss"
    executor._gateway_host = None
    executor._base_url_override = None
    executor._extra_env = {
        "OMNIGENT_CLAUDE_API_KEY_HELPER": "helper-initial",
        "ANTHROPIC_BASE_URL": "https://host/ai-gateway/anthropic",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }

    async def _trigger_refresh():
        # run_turn refreshes at the top, then fails (no real SDK).
        try:
            async for _ in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "",
            ):
                pass
        except Exception:
            pass
        return executor._extra_env.get("OMNIGENT_CLAUDE_API_KEY_HELPER")

    helper = _run(_trigger_refresh())

    assert helper == "helper-initial"
    assert "ANTHROPIC_AUTH_TOKEN" not in executor._extra_env
    assert call_count == 0


def test_codex_executor_uses_cli_auth_command_not_env_token(
    monkeypatch,
):
    """CodexExecutor leaves token refresh to Codex's ``auth.command``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    call_count = 0

    def _counting_read(profile=None):
        nonlocal call_count
        call_count += 1
        return "https://host"

    monkeypatch.setattr(
        "omnigent.inner.codex_executor._databricks_gateway_host",
        _counting_read,
    )

    from omnigent.inner.codex_executor import CodexExecutor

    executor = CodexExecutor.__new__(CodexExecutor)
    executor._databricks = True
    executor._databricks_profile = "oss"
    executor._env = {}

    async def _trigger_refresh():
        try:
            async for _ in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "",
            ):
                pass
        except Exception:
            pass
        return executor._env.get("DATABRICKS_TOKEN")

    token = _run(_trigger_refresh())

    assert token is None
    assert call_count == 0


def test_bearer_auth_current_token_reuses_config_and_strips_prefix() -> None:
    """
    ``_DatabricksBearerAuth.current_token()`` returns the bare bearer (no
    ``"Bearer "`` prefix) from the WRAPPED config's ``authenticate()`` and
    reuses that one config across calls.

    Reuse is the whole point of the per-request auth-tax fix: the SDK serves
    repeat calls from its in-memory token cache instead of re-shelling to the
    Databricks CLI. If ``current_token`` rebuilt a Config per call or failed
    to strip the prefix, this test fails.
    """

    class _CountingConfig:
        """Config double whose authenticate() counts calls."""

        def __init__(self) -> None:
            self.authenticate_calls = 0

        def authenticate(self) -> dict[str, str]:
            self.authenticate_calls += 1
            return {"Authorization": "Bearer dapi-XYZ"}

    cfg = _CountingConfig()
    auth = _DatabricksBearerAuth(cfg, profile_name="oss")

    tokens = [auth.current_token() for _ in range(4)]

    # Bare token (prefix stripped) on every call. A failure here means
    # current_token returned the raw header or the wrong field.
    assert tokens == ["dapi-XYZ"] * 4
    # All 4 calls went through the SAME wrapped config — proving reuse, so
    # the SDK's own cache (not a rebuilt Config) backs repeat calls. If the
    # method rebuilt Config, it would not be this single object's counter.
    assert cfg.authenticate_calls == 4


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Basic dXNlcjpwYXNz"},  # non-Bearer scheme
        {},  # no Authorization header at all
    ],
)
def test_bearer_auth_current_token_none_for_non_bearer(headers: dict[str, str]) -> None:
    """
    ``current_token()`` returns ``None`` for a non-Bearer or empty
    ``Authorization`` header (the system only supports Bearer). Returning the
    raw header would feed callers a credential the Omnigent server can't use.
    """

    class _Config:
        """Config double returning a fixed (non-Bearer) header set."""

        def authenticate(self) -> dict[str, str]:
            return headers

    assert _DatabricksBearerAuth(_Config()).current_token() is None


def test_bearer_auth_current_token_wraps_failure_as_auth_error() -> None:
    """
    ``current_token()`` raises :class:`DatabricksAuthError` when the SDK's
    ``authenticate()`` raises — the same fail-loud contract as ``auth_flow``,
    so token-mint failures surface with a re-login hint instead of silently
    yielding a bad/empty credential.
    """

    class _FailingConfig:
        """Config double whose authenticate() always raises."""

        def authenticate(self) -> dict[str, str]:
            raise RuntimeError("token endpoint unreachable")

    with pytest.raises(DatabricksAuthError):
        _DatabricksBearerAuth(_FailingConfig(), profile_name="oss").current_token()


if __name__ == "__main__":
    unittest.main()


# ── host-keyed resolution (omnigent login pointer records) ─────────


class _StubSdkConfig:
    """Minimal stand-in for ``databricks.sdk.config.Config``.

    Real ``Config`` probes host metadata at construction, which fails
    offline for placeholder hosts — the production seam
    (``_sdk_config``) exists precisely so tests can substitute this.

    :param host: The workspace host the config resolves to.
    :param token: The bearer minted by :meth:`authenticate`.
    """

    def __init__(self, host: str, token: str) -> None:
        self.host = host
        self._token = token

    def authenticate(self) -> dict[str, str]:
        """Return ``Authorization`` headers like the real Config."""
        return {"Authorization": f"Bearer {self._token}"}


def test_resolve_auth_for_host_prefers_matching_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host resolution authenticates via the cfg profile pinned to the host.

    ``databricks auth login --host <ws>`` saves a named profile, and the
    CLI's host-keyed token lookup is unreliable across versions (it can
    miss profile-keyed grants, or return a grant for a different
    workspace). If this regresses to the bare ``databricks-cli`` host
    lookup, the constructed kwargs below change and the test fails.
    """
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[my-ws]\nhost = https://example.databricks.com\ntoken = dapi-fake-token\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    constructed: list[dict[str, str]] = []

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        constructed.append(kwargs)
        assert kwargs == {"profile": "my-ws"}, (
            f"expected the host-matched profile to be tried first, got {kwargs}. "
            "A host/auth_type construction here means the unreliable "
            "databricks-cli host lookup regained priority."
        )
        return _StubSdkConfig(host="https://example.databricks.com", token="dapi-fake-token")

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)

    auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    # The stub's PAT coming back proves the profile-path config is the
    # one wired into the returned auth (not a second construction).
    assert auth.current_token() == "dapi-fake-token"
    assert host == "https://example.databricks.com"
    # Exactly one construction: the matched profile authenticated, so the
    # CLI host fallback must not run at all.
    assert constructed == [{"profile": "my-ws"}]


def test_resolve_auth_for_host_uses_profile_cli_when_sdk_is_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI profiles mint by profile before the SDK, whose host lookup is ambiguous here."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[expired]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
        "[fresh]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    attempts: list[tuple[str, object]] = []

    def _ambiguous_sdk_config(**kwargs: str) -> object:
        attempts.append(("sdk", kwargs))
        raise ValueError(
            "databricks-cli: expired and fresh match "
            "https://example.databricks.com. Use --profile to specify which profile to use"
        )

    def _run_databricks(args: list[str], **kwargs: object) -> SimpleNamespace:
        attempts.append(("cli", args))
        assert "--host" not in args
        profile = args[args.index("--profile") + 1]
        if profile == "expired":
            return SimpleNamespace(returncode=1, stdout="", stderr="expired")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"access_token": "fresh-token"}),
            stderr="",
        )

    monkeypatch.setattr(databricks_executor, "_sdk_config", _ambiguous_sdk_config)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)

    auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    assert auth.current_token() == "fresh-token"
    assert auth.current_token() == "fresh-token"
    assert host == "https://example.databricks.com"
    assert attempts == [
        (
            "cli",
            [
                "/usr/bin/databricks",
                "auth",
                "token",
                "--profile",
                "expired",
                "--output",
                "json",
            ],
        ),
        ("sdk", {"profile": "expired"}),
        (
            "cli",
            [
                "/usr/bin/databricks",
                "auth",
                "token",
                "--profile",
                "fresh",
                "--output",
                "json",
            ],
        ),
    ]


def _fake_profile_sources(
    monkeypatch: pytest.MonkeyPatch, *, stale: set[str], sdk_tokens: dict[str, str]
) -> list[tuple[str, str]]:
    """Fake the SDK and the Databricks CLI per profile and record each attempt.

    :param stale: Profiles whose CLI login has expired.
    :param sdk_tokens: Profiles the SDK authenticates, mapped to their token.
    :returns: The ``(source, profile)`` attempts, in order.
    """
    from omnigent.inner import databricks_executor

    attempts: list[tuple[str, str]] = []

    def _sdk(**kwargs: str) -> _StubSdkConfig:
        attempts.append(("sdk", kwargs["profile"]))
        if kwargs["profile"] not in sdk_tokens:
            raise ValueError("default auth: cannot configure default credentials")
        return _StubSdkConfig(
            host="https://example.databricks.com", token=sdk_tokens[kwargs["profile"]]
        )

    def _cli(args: list[str], **kwargs: object) -> SimpleNamespace:
        profile = args[args.index("--profile") + 1]
        attempts.append(("cli", profile))
        if profile in stale:
            return SimpleNamespace(returncode=1, stdout="", stderr="refresh token is invalid")
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"access_token": f"{profile}-token"}), stderr=""
        )

    monkeypatch.setattr(databricks_executor, "_sdk_config", _sdk)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _cli)
    return attempts


def test_resolve_auth_for_host_mints_cli_profiles_without_the_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A working ``databricks-cli`` profile never loads the SDK (~0.7 s to import)."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[ws]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setitem(sys.modules, "databricks.sdk.config", None)
    attempts = _fake_profile_sources(monkeypatch, stale=set(), sdk_tokens={})

    auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    assert auth.current_token() == "ws-token"
    assert host == "https://example.databricks.com"
    assert attempts == [("cli", "ws")]


def test_cli_mint_reports_the_host_the_profile_configures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI mint returns the workspace URL an SDK mint would, not the caller's spelling."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[ws]\nhost = HTTPS://Example.databricks.com/\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    attempts = _fake_profile_sources(monkeypatch, stale=set(), sdk_tokens={})

    _auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    assert attempts == [("cli", "ws")]
    assert host == "https://Example.databricks.com"


def test_resolve_auth_for_host_tries_the_remembered_profile_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the server accepted a profile, later walks skip the stale login listed first."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[stale]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "[live]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    attempts = _fake_profile_sources(monkeypatch, stale={"stale"}, sdk_tokens={})

    first, _ = databricks_executor._resolve_databricks_auth(host="https://example.databricks.com")
    assert first.current_token() == "live-token"
    assert attempts == [("cli", "stale"), ("sdk", "stale"), ("cli", "live")]
    assert databricks_executor._remembered_profiles() == {}, "minting alone remembers nothing"

    databricks_executor._remember_profile("https://example.databricks.com", "live")
    attempts.clear()
    later, _ = databricks_executor._resolve_databricks_auth(host="https://example.databricks.com")

    assert later.current_token() == "live-token"
    assert attempts == [("cli", "live")]

    databricks_executor._forget_remembered_profile("https://example.databricks.com")
    attempts.clear()
    databricks_executor._resolve_databricks_auth(host="https://example.databricks.com")
    assert attempts[0] == ("cli", "stale")


def test_remembered_profile_matches_any_spelling_of_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host spellings that match the same profiles share one remembered entry."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[stale]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "[live]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    attempts = _fake_profile_sources(monkeypatch, stale={"stale"}, sdk_tokens={})

    databricks_executor._remember_profile("https://Example.databricks.com/", "live")
    databricks_executor._remember_profile("example.databricks.com", "live")
    assert databricks_executor._remembered_profiles() == {"example.databricks.com": "live"}

    databricks_executor._resolve_databricks_auth(host="HTTPS://EXAMPLE.databricks.com")
    assert attempts == [("cli", "live")]

    databricks_executor._forget_remembered_profile("example.databricks.com/")
    assert databricks_executor._remembered_profiles() == {}


def test_remembered_profile_keeps_the_identity_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service principal is never remembered, and the env profile stays first."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[user]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "[sp]\nhost = https://example.databricks.com\n"
        "client_id = svc-id\nclient_secret = svc-secret\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    attempts = _fake_profile_sources(
        monkeypatch, stale={"user", "sp"}, sdk_tokens={"sp": "sp-token"}
    )

    databricks_executor._remember_profile("https://example.databricks.com", "sp")
    assert databricks_executor._remembered_profiles() == {}

    auth, _ = databricks_executor._resolve_databricks_auth(host="https://example.databricks.com")
    assert auth.current_token() == "sp-token"
    assert attempts[0] == ("cli", "user"), "the user's login must be retried first"

    assert databricks_executor._prefer_remembered_profile(
        ["env", "user", "other"], "other", set()
    ) == ["other", "env", "user"]
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "env")
    assert databricks_executor._prefer_remembered_profile(
        ["env", "user", "other"], "other", set()
    ) == ["env", "other", "user"]


def test_resolve_auth_for_host_prefers_the_profile_pinned_to_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a host fronting several workspaces, the ``?o=`` target's profile mints first."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[other]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "workspace_id = 111\n"
        "[unpinned]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "[target]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "workspace_id = 222\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    attempts = _fake_profile_sources(monkeypatch, stale={"target"}, sdk_tokens={})
    host = "https://example.databricks.com"

    # The last-accepted profile was for the other workspace; the target still wins.
    databricks_executor._remember_profile(host, "other")
    auth, _ = databricks_executor._resolve_databricks_auth(host=host, workspace_id="222")

    # Nothing is dropped: an expired target login falls through to the rest.
    assert attempts == [("cli", "target"), ("sdk", "target"), ("cli", "unpinned")]
    assert auth.current_token() == "unpinned-token"

    attempts.clear()
    databricks_executor._resolve_databricks_auth(host=host)
    assert attempts == [("cli", "other")], "without a target the order is unchanged"


def test_workspace_preference_keeps_the_identity_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The env profile stays first and service principals stay behind user profiles."""
    import configparser

    from omnigent.inner import databricks_executor

    config = configparser.ConfigParser()
    config.read_dict(
        {
            "env": {"workspace_id": "111"},
            "user": {"workspace_id": "111"},
            "target": {"workspace_id": "222"},
            "sp": {"workspace_id": "222"},
        }
    )
    ordered = ["env", "user", "target", "sp"]
    prefer = databricks_executor._prefer_profiles_for_workspace

    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    assert prefer(ordered, config, "222", {"sp"}) == ["target", "env", "user", "sp"]
    assert prefer(ordered, config, None, {"sp"}) == ordered
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "env")
    assert prefer(ordered, config, "222", {"sp"}) == ["env", "target", "user", "sp"]


def test_remembered_profiles_survive_a_corrupt_or_unwritable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad memory file falls back to the default order and never fails the resolution."""
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[stale]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
        "[live]\nhost = https://example.databricks.com\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    (tmp_path / databricks_executor._REMEMBERED_PROFILES_FILE).write_text("{not json")
    attempts = _fake_profile_sources(monkeypatch, stale={"stale"}, sdk_tokens={})

    auth, _ = databricks_executor._resolve_databricks_auth(host="https://example.databricks.com")
    assert auth.current_token() == "live-token"
    assert attempts[0] == ("cli", "stale")

    def _read_only(path: Path, payload: object) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr("omnigent.install_ledger.atomic_write_json", _read_only)
    databricks_executor._remember_profile("https://example.databricks.com", "live")
    assert databricks_executor._remembered_profiles() == {}


def test_profile_cli_auth_config_caches_until_token_nears_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The profile CLI fallback does not re-shell for every auth header."""
    from omnigent.inner import databricks_executor

    calls = 0
    timestamps = iter([1000.0, 1001.0, 1020.0])

    def _run_databricks(args: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"access_token": f"token-{calls}", "expires_in": 100}),
            stderr="",
        )

    monkeypatch.setattr(databricks_executor.time, "time", lambda: next(timestamps))
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)

    cfg = databricks_executor._DatabricksCliProfileAuthConfig(
        profile="fresh",
        host="https://example.databricks.com",
    )

    assert cfg.authenticate() == {"Authorization": "Bearer token-1"}
    assert cfg.authenticate() == {"Authorization": "Bearer token-1"}
    assert cfg.authenticate() == {"Authorization": "Bearer token-2"}
    assert calls == 2


_CLI_NOW = dt.datetime(2026, 10, 8, 12, 0, tzinfo=dt.UTC).timestamp()


def _cli_expiry(timestamp: float) -> str:
    """Format *timestamp* like the Databricks CLI's ``expiry``: RFC 3339, nanoseconds, ``Z``."""
    return dt.datetime.fromtimestamp(timestamp, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def test_profile_cli_auth_config_refreshes_at_absolute_expiry_not_stale_expires_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI's ``expires_in`` stays at the original TTL, so it must not outlive ``expiry``.

    A host that cached such a token for a day kept presenting an expired bearer.
    """
    from omnigent.inner import databricks_executor

    clock = _CLI_NOW
    calls = 0

    def _run_databricks(args: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        payload = {
            "access_token": f"token-{calls}",
            "token_type": "Bearer",
            "expiry": _cli_expiry(clock + 3600),
            "expires_in": 86400,
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(databricks_executor.time, "time", lambda: clock)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)

    cfg = databricks_executor._DatabricksCliProfileAuthConfig(
        profile="fresh",
        host="https://example.databricks.com",
    )

    assert cfg.authenticate() == {"Authorization": "Bearer token-1"}
    clock = _CLI_NOW + 1800
    assert cfg.authenticate() == {"Authorization": "Bearer token-1"}
    assert calls == 1
    # Past the real expiry, expires_in alone would still call the token valid for ~23 h.
    clock = _CLI_NOW + 3600 + 1
    assert cfg.authenticate() == {"Authorization": "Bearer token-2"}
    assert calls == 2


@pytest.mark.parametrize(
    ("payload", "expected_ttl"),
    [
        pytest.param(
            {"expiry": _cli_expiry(_CLI_NOW + 3600), "expires_in": 86400},
            3600.0,
            id="absolute-expiry-beats-stale-expires-in",
        ),
        pytest.param(
            {"expiry": _cli_expiry(_CLI_NOW + 86400), "expires_in": 600},
            600.0,
            id="shorter-expires-in-still-shortens",
        ),
        pytest.param({"expiry": _cli_expiry(_CLI_NOW + 3600)}, 3600.0, id="expiry-only"),
        pytest.param({"expires_in": 100}, 100.0, id="expires-in-only"),
        pytest.param({"expires_in": "100"}, 100.0, id="expires-in-only-numeric-string"),
        pytest.param(
            {"expiry": "not-a-timestamp", "expires_in": 100},
            100.0,
            id="unparseable-expiry-falls-back-to-expires-in",
        ),
        pytest.param(
            {"expiry": _cli_expiry(_CLI_NOW + 3600), "expires_in": "soon"},
            3600.0,
            id="unparseable-expires-in-falls-back-to-expiry",
        ),
    ],
)
def test_cli_token_expires_at_uses_earliest_usable_expiry(
    payload: dict[str, object], expected_ttl: float
) -> None:
    """``expiry`` wins over a stale ``expires_in``; either one alone is still honoured."""
    from omnigent.inner import databricks_executor

    expires_at = databricks_executor._databricks_cli_token_expires_at(payload, now=_CLI_NOW)

    assert expires_at == pytest.approx(_CLI_NOW + expected_ttl, abs=1e-6)


@pytest.mark.parametrize(
    "payload",
    [{}, {"expiry": "not-a-timestamp"}, {"expires_in": "soon"}],
    ids=["empty", "unparseable-expiry", "unparseable-expires-in"],
)
def test_cli_token_expires_at_defaults_without_a_usable_expiry(
    payload: dict[str, object],
) -> None:
    """With neither field usable, the token is cached for the conservative default TTL."""
    from omnigent.inner import databricks_executor

    expires_at = databricks_executor._databricks_cli_token_expires_at(payload, now=_CLI_NOW)

    assert expires_at == _CLI_NOW + databricks_executor._CLI_TOKEN_DEFAULT_TTL_SECONDS


@pytest.mark.parametrize(
    ("expiry", "expected"),
    [
        pytest.param(
            "2026-10-09T06:42:32.629044447Z",
            dt.datetime(2026, 10, 9, 6, 42, 32, 629044, tzinfo=dt.UTC),
            id="cli-nanoseconds-zulu",
        ),
        pytest.param(
            "2026-10-09T06:42:32.5Z",
            dt.datetime(2026, 10, 9, 6, 42, 32, 500000, tzinfo=dt.UTC),
            id="trimmed-fraction",
        ),
        pytest.param(
            "2026-10-09T06:42:32Z",
            dt.datetime(2026, 10, 9, 6, 42, 32, tzinfo=dt.UTC),
            id="whole-seconds",
        ),
        pytest.param(
            "2026-10-08T23:42:32.629044447-07:00",
            dt.datetime(2026, 10, 9, 6, 42, 32, 629044, tzinfo=dt.UTC),
            id="non-utc-offset",
        ),
        pytest.param(
            "2026-10-09T06:42:32",
            dt.datetime(2026, 10, 9, 6, 42, 32, tzinfo=dt.UTC),
            id="naive-is-utc",
        ),
    ],
)
def test_cli_token_expires_at_parses_cli_expiry_formats(
    expiry: str, expected: dt.datetime
) -> None:
    """The CLI's nanosecond ``Z`` timestamps parse instead of silently hitting a fallback."""
    from omnigent.inner import databricks_executor

    # No expires_in, so a failed parse would surface as the default TTL, not the expiry.
    expires_at = databricks_executor._databricks_cli_token_expires_at(
        {"expiry": expiry}, now=_CLI_NOW
    )

    assert expires_at == pytest.approx(expected.timestamp(), abs=1e-6)


def test_profile_cli_token_error_does_not_include_stdout_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero CLI exit never reports stdout, which may contain a token."""
    from omnigent.inner import databricks_executor

    def _run_databricks(args: list[str], **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps({"access_token": "secret-token"}),
            stderr="",
        )

    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)

    with pytest.raises(ValueError) as exc:
        databricks_executor._databricks_cli_profile_token("fresh")

    assert "secret-token" not in str(exc.value)
    assert str(exc.value) == "databricks auth token --profile fresh failed"


def test_resolve_auth_for_host_falls_back_to_cli_when_no_profile_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no cfg profile pinned to the host, the CLI host lookup runs.

    Cfg-less machines (fresh laptop, CI) have only the host-keyed OAuth
    cache from ``databricks auth login --host`` — dropping this fallback
    would strand them.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "absent"))

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        # The only construction allowed is the host-keyed CLI lookup —
        # a profile= construction here means a phantom profile matched.
        assert kwargs == {
            "host": "https://example.databricks.com",
            "auth_type": "databricks-cli",
        }, f"unexpected Config construction: {kwargs}"
        return _StubSdkConfig(host="https://example.databricks.com", token="tok-cli")

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)

    auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    assert auth.current_token() == "tok-cli"
    assert host == "https://example.databricks.com"


def test_profiles_for_host_normalizes_scheme_and_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host matching ignores scheme and trailing slashes, in file order.

    ``databrickscfg`` hosts appear both with and without ``https://`` and
    trailing ``/`` in the wild; a strict string compare would silently
    miss the profile and fall through to the unreliable CLI host lookup.
    """
    from omnigent.inner.databricks_executor import _databrickscfg_profiles_for_host

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[bare]\nhost = example.databricks.com\ntoken = t1\n"
        "[slashed]\nhost = https://example.databricks.com/\ntoken = t2\n"
        "[other]\nhost = https://other.databricks.com\ntoken = t3\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    matches = _databrickscfg_profiles_for_host("https://example.databricks.com")

    # Both spellings of the host match; the unrelated workspace does not.
    assert matches == ["bare", "slashed"]


def test_profiles_for_host_missing_file_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No config file → no profile candidates (CLI fallback territory)."""
    from omnigent.inner.databricks_executor import _databrickscfg_profiles_for_host

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "absent"))

    assert _databrickscfg_profiles_for_host("https://example.databricks.com") == []


def _write_sp_and_user_cfg(tmp_path: Path) -> Path:
    """Write a cfg with an M2M SP section before the user's [DEFAULT] section.

    Both point at the same workspace host — the layout where a naive
    file-order walk selects the service principal over the user.

    :param tmp_path: Temporary directory for the config file.
    :returns: The path to the written config file.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[sp]\n"
        "host = https://example.databricks.com\n"
        "client_id = svc-id\n"
        "client_secret = svc-secret\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    return cfg_path


def test_host_selection_order_prefers_user_profile_over_m2m_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A U2M user profile outranks an M2M SP that comes first in the file.

    An SP's static client credentials always authenticate, so if it is
    tried first it silently wins and the host registers under the wrong
    identity (invisible to the SSO-signed-in app user).
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
        _order_profiles_by_identity_preference,
    )

    def _host_profile_selection_order(host: str) -> list[str]:
        return _order_profiles_by_identity_preference(
            *_databrickscfg_host_matches_and_sp_sections(host)
        )

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    assert _host_profile_selection_order("https://example.databricks.com") == [
        "DEFAULT",
        "sp",
    ]


def test_host_selection_order_env_profile_wins_even_when_it_is_an_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DATABRICKS_CONFIG_PROFILE is an explicit choice — it goes first.

    Explicit intent outranks the identity heuristic: a user who exports
    the SP profile's name gets the SP, and one who exports DEFAULT gets
    their own profile even when the SP is first in the file.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
        _order_profiles_by_identity_preference,
    )

    def _host_profile_selection_order(host: str) -> list[str]:
        return _order_profiles_by_identity_preference(
            *_databrickscfg_host_matches_and_sp_sections(host)
        )

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "sp")
    assert _host_profile_selection_order("https://example.databricks.com") == [
        "sp",
        "DEFAULT",
    ]

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "DEFAULT")
    assert _host_profile_selection_order("https://example.databricks.com") == [
        "DEFAULT",
        "sp",
    ]


def test_host_selection_order_env_profile_for_other_host_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An env profile pinned to a DIFFERENT workspace does not reorder.

    The host= path resolves a specific workspace; a profile name that
    doesn't match that host must not jump the queue (it isn't even a
    candidate).
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
        _order_profiles_by_identity_preference,
    )

    def _host_profile_selection_order(host: str) -> list[str]:
        return _order_profiles_by_identity_preference(
            *_databrickscfg_host_matches_and_sp_sections(host)
        )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[sp]\n"
        "host = https://example.databricks.com\n"
        "client_id = svc-id\n"
        "client_secret = svc-secret\n"
        "[elsewhere]\n"
        "host = https://other.databricks.com\n"
        "auth_type = databricks-cli\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "elsewhere")

    assert _host_profile_selection_order("https://example.databricks.com") == [
        "DEFAULT",
        "sp",
    ]


def test_host_selection_order_sp_only_config_still_offers_the_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SP-only machine keeps working: the SP stays a candidate.

    Deprioritising is not dropping — CI boxes whose only credential is a
    service principal must still resolve auth for the host.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
        _order_profiles_by_identity_preference,
    )

    def _host_profile_selection_order(host: str) -> list[str]:
        return _order_profiles_by_identity_preference(
            *_databrickscfg_host_matches_and_sp_sections(host)
        )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[sp]\n"
        "host = https://example.databricks.com\n"
        "client_id = svc-id\n"
        "client_secret = svc-secret\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    assert _host_profile_selection_order("https://example.databricks.com") == ["sp"]


def test_sp_sections_not_polluted_by_default_section_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[DEFAULT]'s auth_type must not leak into named SP sections.

    ConfigParser inherits default-section keys into every section; a
    [DEFAULT] carrying ``auth_type = databricks-cli`` would then make an
    SP section (client_id/client_secret, no own auth_type) look like a
    user profile and defeat the deprioritisation.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))

    # The SP set (second element) classifies every section regardless of host.
    _matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(
        "https://example.databricks.com"
    )
    assert sp_sections == {"sp"}


def test_sp_section_with_explicit_user_auth_type_is_not_an_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A section with client creds but a user auth_type stays a user profile.

    ``auth_type`` is the SDK's explicit selector; when it names an
    interactive/user mode the stray client keys don't make it a machine
    identity.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[mixed]\n"
        "host = https://example.databricks.com\n"
        "client_id = stray-id\n"
        "client_secret = stray-secret\n"
        "auth_type = databricks-cli\n"
        "[m2m]\n"
        "host = https://example.databricks.com\n"
        "auth_type = oauth-m2m\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    _matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(
        "https://example.databricks.com"
    )
    assert sp_sections == {"m2m"}


def test_azure_service_principal_fields_are_classified_as_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Azure SP (azure_client_id/secret, no explicit auth_type) is an SP.

    The databricks-sdk configures an Azure service principal with
    ``azure_client_id`` / ``azure_client_secret`` and often no explicit
    ``auth_type``. If it were not classified as an SP it would land in the
    "user" bucket and could keep precedence over a real user profile for the
    same host — re-weakening the ordering.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[azure-sp]\n"
        "host = https://example.databricks.com\n"
        "azure_client_id = azure-id\n"
        "azure_client_secret = azure-secret\n"
        "azure_tenant_id = tenant\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    _matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(
        "https://example.databricks.com"
    )
    assert sp_sections == {"azure-sp"}


def test_federated_oidc_machine_auth_types_are_classified_as_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Federated-OIDC machine flows are classified as SPs, not user profiles.

    Machine flows like ``github-oidc`` / ``env-oidc`` carry no
    client_secret pair, so the credential heuristic alone would miss them
    and drop them in the "user" bucket — where they could outrank a real
    U2M/PAT profile for the same host, the same mis-ranking this ordering
    exists to prevent. They must be recognized by ``auth_type``.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[gh-oidc]\n"
        "host = https://example.databricks.com\n"
        "auth_type = github-oidc\n"
        "[env-oidc]\n"
        "host = https://example.databricks.com\n"
        "auth_type = env-oidc\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    _matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(
        "https://example.databricks.com"
    )
    assert sp_sections == {"gh-oidc", "env-oidc"}


def test_cloud_machine_auth_types_are_classified_as_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GCP service accounts, Azure MSI, and metadata-service are machine identities.

    Like the federated-OIDC flows, these SDK machine ``auth_type``s carry
    no client_secret pair, so the credential heuristic alone would miss
    them and drop them in the "user" bucket — where a GCP service account
    or Azure managed identity could outrank a real user profile for the
    same host. They must be recognized by ``auth_type``.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[gcp-sa]\n"
        "host = https://example.databricks.com\n"
        "auth_type = google-credentials\n"
        "[gcp-id]\n"
        "host = https://example.databricks.com\n"
        "auth_type = google-id\n"
        "[azure-mi]\n"
        "host = https://example.databricks.com\n"
        "auth_type = azure-msi\n"
        "[metadata]\n"
        "host = https://example.databricks.com\n"
        "auth_type = metadata-service\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    _matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(
        "https://example.databricks.com"
    )
    assert sp_sections == {"gcp-sa", "gcp-id", "azure-mi", "metadata"}


def test_resolve_auth_for_host_prefers_user_over_gcp_service_account_first_in_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A GCP service account first in the file must not outrank the user.

    ``google-credentials`` carries no client_secret pair, so before it was
    added to the machine set it fell into the "user" bucket and a
    first-in-file GCP service account still won — the exact wrong-identity
    bug, unresolved for GCP. The user profile must win, and a stale-user
    fallthrough to the service account must still warn.
    """
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[gcp-sa]\n"
        "host = https://example.databricks.com\n"
        "auth_type = google-credentials\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        token = "sa-token" if kwargs.get("profile") == "gcp-sa" else "user-token"
        return _StubSdkConfig(host="https://example.databricks.com", token=token)

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)

    # Healthy user wins over the first-in-file GCP service account.
    auth, _host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )
    assert auth.current_token() == "user-token"

    # When the user profile fails, the fallthrough to the SA warns (naming it).
    def _user_fails(**kwargs: str) -> _StubSdkConfig:
        if kwargs.get("profile") == "gcp-sa":
            return _StubSdkConfig(host="https://example.databricks.com", token="sa-token")
        raise ValueError("DEFAULT: token expired")

    monkeypatch.setattr(databricks_executor, "_sdk_config", _user_fails)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(
        databricks_executor.subprocess,
        "run",
        lambda args, **kw: SimpleNamespace(returncode=1, stdout="", stderr="expired"),
    )
    with caplog.at_level("WARNING", logger=databricks_executor.logger.name):
        auth, _host = databricks_executor._resolve_databricks_auth(
            host="https://example.databricks.com"
        )
    assert auth.current_token() == "sa-token"
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("service principal 'gcp-sa'" in m and "DEFAULT" in m for m in warnings), warnings


def test_resolve_auth_for_host_env_profile_selects_sp_over_valid_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit DATABRICKS_CONFIG_PROFILE naming the SP wins end-to-end.

    Ordering puts users ahead of SPs by default, but an explicit env
    selection is intent and must win even when a valid user profile matches
    the same host. The ordering unit test covers this; this asserts the
    resolver actually mints the SP's token, not the user's.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "sp")

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        token = "sp-token" if kwargs.get("profile") == "sp" else "user-token"
        return _StubSdkConfig(host="https://example.databricks.com", token=token)

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)

    auth, _host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )
    assert auth.current_token() == "sp-token"


def test_section_with_explicit_empty_host_does_not_inherit_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit empty ``host =`` overrides inheritance to no host.

    Key-presence, not truthiness: a section that writes ``host =`` (empty)
    has opted out of the workspace, so it must not fall back to [DEFAULT]'s
    host and spuriously match — matching ConfigParser's own semantics.
    """
    from omnigent.inner.databricks_executor import (
        _databrickscfg_host_matches_and_sp_sections,
    )

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[blank-host]\n"
        "host =\n"
        "auth_type = databricks-cli\n"
        "[inherits]\n"
        "auth_type = databricks-cli\n"
        "[DEFAULT]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    matches, _sp = _databrickscfg_host_matches_and_sp_sections("https://example.databricks.com")
    # `inherits` (no host key) inherits DEFAULT's host and matches; DEFAULT
    # itself matches; `blank-host` (explicit empty) opted out and does not.
    assert "blank-host" not in matches
    assert set(matches) == {"inherits", "DEFAULT"}


def test_resolve_auth_for_host_selects_user_token_over_sp_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end through the host= path: the user's bearer wins, not the SP's."""
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        token = "sp-token" if kwargs.get("profile") == "sp" else "user-token"
        return _StubSdkConfig(host="https://example.databricks.com", token=token)

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)

    auth, host = databricks_executor._resolve_databricks_auth(
        host="https://example.databricks.com"
    )

    assert auth.current_token() == "user-token"
    assert host == "https://example.databricks.com"


def test_resolve_auth_for_host_warns_when_stale_user_falls_through_to_sp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stale user profile that fails auth must warn before the SP wins.

    Ordering deprioritizes the SP but does not drop it: if the preferred
    user profile fails to authenticate (e.g. an expired OAuth grant) while
    the SP's static creds still mint, the host would silently register
    under the service principal again — the original wrong-identity bug,
    just triggered by a stale token. The fallback must be loud so the user
    is not left with an empty host picker without explanation.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(_write_sp_and_user_cfg(tmp_path)))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    def _fake_sdk_config(**kwargs: str) -> _StubSdkConfig:
        # The user's [DEFAULT] OAuth grant is expired; only the SP mints.
        if kwargs.get("profile") == "sp":
            return _StubSdkConfig(host="https://example.databricks.com", token="sp-token")
        raise ValueError("DEFAULT: token expired")

    def _run_databricks(args: list[str], **kwargs: object) -> SimpleNamespace:
        # The CLI fallback for the expired user profile also fails.
        return SimpleNamespace(returncode=1, stdout="", stderr="expired")

    monkeypatch.setattr(databricks_executor, "_sdk_config", _fake_sdk_config)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)

    with caplog.at_level("WARNING", logger=databricks_executor.logger.name):
        auth, _host = databricks_executor._resolve_databricks_auth(
            host="https://example.databricks.com"
        )

    # The SP is still used (SP-only reachability is preserved)...
    assert auth.current_token() == "sp-token"
    # ...but the fallback is announced, naming the SP and the failed user profile.
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("service principal 'sp'" in m and "DEFAULT" in m for m in warnings), warnings


def test_stream_ended_without_finish_reason_with_content_completes() -> None:
    """A truncated stream that still produced text surfaces that text as a
    TurnComplete (not an error) — only the empty case is fatal (#1118)."""

    async def _t() -> None:
        # Content arrives, then the stream ends without a finish_reason.
        chunks = [FakeStreamChunk(choices=[FakeStreamChoice(delta=FakeDelta(content="partial"))])]
        executor = DatabricksExecutor(client=FakeClient(chunks))

        events = [
            e
            async for e in executor.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                config=ExecutorConfig(model="databricks-kimi-k2-6"),
            )
        ]

        assert not [e for e in events if isinstance(e, ExecutorError)]
        turn_events = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_events) == 1
        assert turn_events[0].response == "partial"

    _run(_t())


def test_databrickscfg_workspace_id_for_host_reads_matching_profile(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """The workspace id is read from the ~/.databrickscfg profile matching the host.

    ``databricks auth login`` records the resolved workspace id per profile;
    matching is scheme-insensitive and trailing-slash tolerant, so a bare-host
    cfg entry matches an ``https://`` query.
    """
    cfg = tmp_path / "databrickscfg"
    cfg.write_text(
        textwrap.dedent(
            """
            [acme]
            host = https://acme.databricks.com
            workspace_id = 4242424242424242
            auth_type = databricks-cli

            [no-ws]
            host = https://plain.databricks.com
            auth_type = databricks-cli
            """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))

    assert databrickscfg_workspace_id_for_host("https://acme.databricks.com") == "4242424242424242"
    # A profile without the field, and an unknown host, both resolve to None.
    assert databrickscfg_workspace_id_for_host("https://plain.databricks.com") is None
    assert databrickscfg_workspace_id_for_host("https://other.databricks.com") is None


def test_databrickscfg_workspace_id_for_profile_reads_exact_profile(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """Profile-based workspace lookup does not pick another matching host."""
    cfg = tmp_path / "databrickscfg"
    cfg.write_text(
        textwrap.dedent(
            """
            [DEFAULT]
            workspace_id = default-ws

            [expired]
            host = https://acme.databricks.com
            workspace_id = workspace-a
            auth_type = databricks-cli

            [fresh]
            host = https://acme.databricks.com
            workspace_id = workspace-b
            auth_type = databricks-cli
            """
        ).lstrip()
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))

    assert databrickscfg_workspace_id_for_profile("fresh") == "workspace-b"
    assert databrickscfg_workspace_id_for_profile("expired") == "workspace-a"
    assert databrickscfg_workspace_id_for_profile("DEFAULT") == "default-ws"
    assert databrickscfg_workspace_id_for_profile("missing") is None


def test_databrickscfg_workspace_id_for_host_missing_file_returns_none(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """A missing ~/.databrickscfg never raises — it resolves to None."""
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "absent"))
    assert databrickscfg_workspace_id_for_host("https://acme.databricks.com") is None


@pytest.mark.parametrize(
    "stale_headers",
    [None, {}, {"Authorization": "Basic invalid"}, {"Authorization": "Bearer "}],
    ids=["exception", "missing-header", "non-bearer", "empty-bearer"],
)
@pytest.mark.parametrize("credentials_repaired", [True, False], ids=["repaired", "unavailable"])
def test_reused_token_source_re_resolves_when_cached_auth_goes_stale(
    monkeypatch, stale_headers, credentials_repaired
):
    """A stale cached auth is replaced before retrying the mint."""
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    class _Cfg:
        def __init__(self, token):
            self.token = token
            self.stale = False

        def authenticate(self):
            if self.stale:
                if stale_headers is None:
                    raise FileNotFoundError("baked CLI binary path was deleted")
                return stale_headers
            return {"Authorization": f"Bearer {self.token}"}

    cfgs = []

    def _fake_resolve(profile=None, *, host=None):
        cfgs.append(_Cfg(f"tok-{len(cfgs) + 1}"))
        cfgs[-1].stale = len(cfgs) > 1 and not credentials_repaired
        return _DatabricksBearerAuth(cfgs[-1], profile_name=None), "https://ex.test"

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _fake_resolve
    )

    source = _ReusedDatabricksTokenSource()
    assert source.current_token() == "tok-1"
    assert source.current_token() == "tok-1"
    assert len(cfgs) == 1, "happy-path mints must reuse the resolved auth"

    cfgs[0].stale = True
    refreshed = source.current_token()
    assert refreshed == "tok-2" if credentials_repaired else not refreshed
    assert len(cfgs) == 2
    refreshed_again = source.current_token()
    assert refreshed_again == "tok-2" if credentials_repaired else not refreshed_again
    assert len(cfgs) == (2 if credentials_repaired else 3)


@pytest.mark.parametrize(
    ("initial_host", "next_host"),
    [
        (None, "https://workspace.example.test"),
        ("https://old.example.test", "https://workspace.example.test"),
        ("https://old.example.test", None),
    ],
    ids=["paired", "repaired", "removed"],
)
@pytest.mark.parametrize("available", [True, False], ids=["available", "unavailable"])
def test_reused_token_source_follows_saved_workspace_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: _Path,
    initial_host: str | None,
    next_host: str | None,
    available: bool,
) -> None:
    """Re-login changes the source even when the SDK config file is unchanged."""
    from omnigent import cli_auth
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    monkeypatch.setattr(cli_auth, "_token_file_path", lambda: tmp_path / "auth_tokens.json")
    server = "https://server.example.test"
    if initial_host is not None:
        cli_auth.store_databricks_auth(server, initial_host)

    class _Cfg:
        def __init__(self, token: str) -> None:
            self.token = token

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {self.token}"}

    resolutions: list[str | None] = []

    def _resolve(profile=None, *, host=None):
        assert profile is None
        resolutions.append(host)
        if len(resolutions) > 1 and not available:
            raise DatabricksAuthError("workspace credentials unavailable")
        return _DatabricksBearerAuth(_Cfg(f"token-{len(resolutions)}")), host

    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", _resolve)
    source = _ReusedDatabricksTokenSource(server)
    assert source.current_token() == "token-1"
    assert source.current_token() == "token-1"
    assert resolutions == [initial_host]

    if next_host is None:
        cli_auth.clear_token(server)
    else:
        cli_auth.store_databricks_auth(server, next_host)

    assert source.current_token() == ("token-2" if available else None)
    assert resolutions == [initial_host, next_host]
    if available:
        assert source.current_token() == "token-2"
        assert len(resolutions) == 2


def test_reused_token_source_retries_resolution_after_failure(monkeypatch):
    """A failed resolution is retried on the next mint."""
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    class _Cfg:
        def authenticate(self):
            return {"Authorization": "Bearer tok-late"}

    available = {"ok": False}

    def _fake_resolve(profile=None, *, host=None):
        if not available["ok"]:
            raise DatabricksAuthError("not logged in")
        return _DatabricksBearerAuth(_Cfg(), profile_name=None), "https://ex.test"

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _fake_resolve
    )

    source = _ReusedDatabricksTokenSource()
    assert source.current_token() is None
    assert source.failure_reason == "not logged in"
    available["ok"] = True
    assert source.current_token() == "tok-late"
    assert source.failure_reason is None


def test_reused_token_source_clears_failure_after_cached_mint_succeeds(monkeypatch):
    """A mint failure on resolved auth is cleared once that cached auth mints again."""
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    mint_succeeds = {"ok": False}

    class _Cfg:
        def authenticate(self):
            if not mint_succeeds["ok"]:
                raise DatabricksAuthError("token endpoint unavailable")
            return {"Authorization": "Bearer tok-recovered"}

    resolutions = []

    def _fake_resolve(profile=None, *, host=None):
        resolutions.append(host)
        return _DatabricksBearerAuth(_Cfg(), profile_name=None), "https://ex.test"

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _fake_resolve
    )

    source = _ReusedDatabricksTokenSource()
    assert source.current_token() is None
    assert source.failure_reason is not None
    mint_succeeds["ok"] = True
    assert source.current_token() == "tok-recovered"
    assert len(resolutions) == 1, "the recovered mint must come from the cached auth"
    assert source.failure_reason is None


def test_reused_token_source_logs_first_failure_until_resolution_succeeds(monkeypatch, caplog):
    """Only the first failure after a success is logged; a recovery re-arms it."""
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    class _Cfg:
        def authenticate(self):
            raise DatabricksAuthError("mint failed")

    outcomes = iter(["not logged in", "profile DEFAULT not found", None, "not logged in"])

    def _fake_resolve(profile=None, *, host=None):
        cause = next(outcomes)
        if cause is not None:
            raise DatabricksAuthError(cause)
        return _DatabricksBearerAuth(_Cfg(), profile_name=None), "https://ex.test"

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _fake_resolve
    )

    source = _ReusedDatabricksTokenSource()
    reasons = []
    with caplog.at_level("INFO", logger="omnigent.inner.databricks_executor"):
        for _ in range(4):
            assert source.current_token() is None
            reasons.append(source.failure_reason)

    messages = [r.getMessage() for r in caplog.records if "SDK auth unavailable" in r.getMessage()]
    assert messages == [
        "Databricks SDK auth unavailable: DatabricksAuthError: not logged in",
        "Databricks SDK auth unavailable: DatabricksAuthError: not logged in",
    ]
    # Every failure, logged or not, stays available for the caller's error message.
    assert reasons == [
        "not logged in",
        "profile DEFAULT not found",
        "Databricks authentication failed for profile None. Run: databricks auth login",
        "not logged in",
    ]


@pytest.mark.parametrize("config_file_env", ["absolute", "tilde"])
def test_reused_token_source_picks_up_a_rotated_pat_profile(
    config_file_env: str,
    tmp_path: _Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_databricks_env: None,
) -> None:
    """A PAT profile rewritten on disk is served on the next mint, without a restart.

    The profile is reached through a symlink and replaced atomically, the way a
    credential agent rotates a short-lived token behind ``~/.databrickscfg``.
    The ``tilde`` case sets ``DATABRICKS_CONFIG_FILE`` to a literal
    ``~/.databrickscfg``, which the SDK expands.
    """
    from omnigent.inner.databricks_executor import _ReusedDatabricksTokenSource

    write_profile, resolve = _rotating_pat_profile(tmp_path, monkeypatch)
    if config_file_env == "tilde":
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "~/.databrickscfg")
    resolutions: list[object] = []

    def _counting_resolve(profile=None, *, host=None, workspace_id=None):
        resolutions.append(None)
        return resolve(profile, host=host, workspace_id=workspace_id)

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _counting_resolve
    )

    write_profile("tok-1")
    source = _ReusedDatabricksTokenSource()
    assert source.current_token() == "tok-1"
    assert source.current_token() == "tok-1"
    assert len(resolutions) == 1, "an unchanged profile must reuse the resolved auth"

    write_profile("tok-2")
    assert source.current_token() == "tok-2", "the source kept the token from the old profile"
    assert source.current_token() == "tok-2"
    assert len(resolutions) == 2


def test_reused_token_source_without_a_config_file_resolves_once(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """Auth that needs no config file (e.g. env vars) keeps reusing its resolution."""
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "absent"))

    class _Cfg:
        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer tok-env"}

    resolutions: list[_Cfg] = []

    def _fake_resolve(profile=None, *, host=None):
        resolutions.append(_Cfg())
        return _DatabricksBearerAuth(resolutions[-1], profile_name=None), "https://ex.test"

    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth", _fake_resolve
    )

    source = _ReusedDatabricksTokenSource()
    for _ in range(3):
        assert source.current_token() == "tok-env"
    assert len(resolutions) == 1


def _rotating_pat_profile(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[[str], None], Callable[..., object]]:
    """Point the config file at a symlinked PAT profile that can be rotated.

    :returns: ``(write_profile, resolve)`` — ``write_profile(token)`` atomically
        replaces the profile, and ``resolve`` builds auth that reads the token
        once at construction, like the SDK's PAT provider.
    """
    import configparser

    from omnigent.inner.databricks_executor import _DatabricksBearerAuth

    target = tmp_path / "credentials" / "databrickscfg"
    target.parent.mkdir()
    link = tmp_path / ".databrickscfg"
    link.symlink_to(target)
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(link))

    def _write_profile(token: str) -> None:
        staged = target.with_name("databrickscfg.tmp")
        staged.write_text(f"[DEFAULT]\nhost = https://ex.test\nauth_type = pat\ntoken = {token}\n")
        staged.replace(target)

    class _PatCfg:
        def __init__(self) -> None:
            parser = configparser.ConfigParser()
            parser.read(link)
            self._token = parser["DEFAULT"]["token"]

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {self._token}"}

    def _resolve(profile=None, *, host=None, workspace_id=None):
        return _DatabricksBearerAuth(_PatCfg(), profile_name=None), "https://ex.test"

    return _write_profile, _resolve


def test_reused_token_source_keeps_a_late_old_resolution_stale(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """A resolution that finishes after a newer one never hides the rotation.

    Mint A resolves the old profile; the profile rotates and mint B resolves
    and publishes the new token; then A publishes. The old auth A installs
    must still read as stale, so the next mint serves the rotated token.
    """
    from omnigent.inner.databricks_executor import _ReusedDatabricksTokenSource

    write_profile, resolve = _rotating_pat_profile(tmp_path, monkeypatch)
    monkeypatch.setattr("omnigent.inner.databricks_executor._resolve_databricks_auth", resolve)
    write_profile("tok-1")
    source = _ReusedDatabricksTokenSource()
    resolve_once = source._resolve
    interleaved = {"done": False}

    def _resolve_then_let_b_publish():
        resolved = resolve_once()
        if not interleaved["done"]:
            interleaved["done"] = True
            write_profile("tok-2")
            assert source.current_token() == "tok-2"
        return resolved

    monkeypatch.setattr(source, "_resolve", _resolve_then_let_b_publish)

    assert source.current_token() == "tok-1"
    assert source.current_token() == "tok-2", "the late old resolution hid the rotation"


def test_reused_token_source_adopt_keeps_the_resolution_time_config_file(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """Adopted auth resolved before a rotation is replaced on the next mint."""
    from omnigent.inner.databricks_executor import (
        _resolve_databricks_auth,
        _ReusedDatabricksTokenSource,
    )

    write_profile, resolve = _rotating_pat_profile(tmp_path, monkeypatch)
    monkeypatch.setattr("omnigent.inner.databricks_executor._discover_databricks_auth", resolve)
    write_profile("tok-1")
    verified, _host = _resolve_databricks_auth()
    write_profile("tok-2")

    source = _ReusedDatabricksTokenSource()
    source.adopt(verified)
    assert source.current_token() == "tok-2", "adopt marked the old auth as current"

    current, _host = _resolve_databricks_auth()
    source.adopt(current)
    assert source.current_token() == "tok-2"
    assert source._cached is not None and source._cached[0] is current, (
        "auth adopted from the current file must be reused"
    )


def test_reused_token_source_adopt_keeps_resolution_time_workspace(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth verified before re-login cannot be adopted for the new workspace."""
    from omnigent import cli_auth
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _resolve_databricks_auth,
        _ReusedDatabricksTokenSource,
    )

    monkeypatch.setattr(cli_auth, "_token_file_path", lambda: tmp_path / "auth_tokens.json")
    server = "https://server.example.test"
    old_host = "https://old.example.test"
    new_host = "https://workspace.example.test"

    class _Cfg:
        def __init__(self, token: str) -> None:
            self.token = token

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {self.token}"}

    def _discover(profile=None, *, host=None, workspace_id=None):
        token = "old-token" if host == old_host else "new-token"
        return _DatabricksBearerAuth(_Cfg(token)), host

    monkeypatch.setattr("omnigent.inner.databricks_executor._discover_databricks_auth", _discover)
    cli_auth.store_databricks_auth(server, old_host)
    verified, _ = _resolve_databricks_auth(host=old_host)
    cli_auth.store_databricks_auth(server, new_host)

    source = _ReusedDatabricksTokenSource(server)
    source.adopt(verified)
    assert source.current_token() == "new-token"

    current, _ = _resolve_databricks_auth(host=new_host)
    source.adopt(current)
    assert source.current_token() == "new-token"
    assert source._cached is not None and source._cached[0] is current


def test_reused_token_source_re_resolves_adopted_auth_without_provenance(
    tmp_path: _Path, monkeypatch: pytest.MonkeyPatch, clean_databricks_env: None
) -> None:
    """Auth built outside ``_resolve_databricks_auth`` is re-resolved on the next mint."""
    from omnigent.inner.databricks_executor import (
        _DatabricksBearerAuth,
        _ReusedDatabricksTokenSource,
    )

    write_profile, resolve = _rotating_pat_profile(tmp_path, monkeypatch)
    monkeypatch.setattr("omnigent.inner.databricks_executor._discover_databricks_auth", resolve)
    write_profile("tok-1")

    class _Cfg:
        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer tok-unknown"}

    source = _ReusedDatabricksTokenSource()
    source.adopt(_DatabricksBearerAuth(_Cfg(), profile_name=None))
    assert source.current_token() == "tok-1"
