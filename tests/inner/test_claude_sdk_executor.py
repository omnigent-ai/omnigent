"""Tests for ClaudeSDKExecutor."""

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _to_anthropic_content_blocks
from omnigent.inner.executor import (
    INTERRUPTION_MARKER_TEXT,
    ExecutorConfig,
    ExecutorError,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnCancelled,
    TurnComplete,
)
from omnigent.inner.native_attachments import framework_notice_block, framework_text_notice_block
from tests._helpers.live_server import terminate_process
from tests._helpers.managed_mcp import expand_entry_value
from tests._helpers.stdio_jsonrpc import read_json_line, write_json_line


@pytest.fixture
def scripted_sdk_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scripted clients do not discover or prepare an installed native CLI."""
    monkeypatch.setattr("omnigent.inner.claude_sdk_executor._find_system_claude", lambda: None)


class _SDKClient:
    """Quiet SDK lifecycle; scenarios override the interactions they exercise."""

    def __init__(self, options, transport=None):
        self.options = options
        self.transport = transport

    async def connect(self):
        return None

    async def query(self, prompt, session_id="default"):
        return None

    async def disconnect(self):
        return None


def _sdk_types():
    """Fresh stand-in message types and option container for one scenario."""

    class SDKTypes:
        AssistantMessage = type("AssistantMessage", (), {})
        UserMessage = type("UserMessage", (), {})
        SystemMessage = type("SystemMessage", (), {})
        ResultMessage = type("ResultMessage", (), {})
        StreamEvent = type("StreamEvent", (), {})

        class ClaudeAgentOptions:
            def __init__(self, **kwargs):
                from claude_agent_sdk import ClaudeAgentOptions

                self.__dict__.update(ClaudeAgentOptions().__dict__)
                self.__dict__.update(kwargs)

    return SDKTypes


class _SDKTools:
    """MCP tool metadata exposed by the scripted SDK."""

    @staticmethod
    def tool(name, desc, params):
        def decorator(handler):
            return type(
                "Tool",
                (),
                {"name": name, "description": desc, "parameters": params, "handler": handler},
            )()

        return decorator

    @staticmethod
    def create_sdk_mcp_server(**kwargs):
        return kwargs


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _long_prior_messages():
    """Four prior messages of roughly 1,000 estimated replay tokens each."""
    return [
        {"role": role, "content": f"turn-{index} " + "x" * 3000}
        for index, role in enumerate(("user", "assistant", "user", "assistant"))
    ]


# ---------------------------------------------------------------------------
# Tests: Prompt extraction
# ---------------------------------------------------------------------------


class TestPromptExtraction(unittest.TestCase):
    def _make_executor(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        return ClaudeSDKExecutor()

    def test_resumed_session_uses_last_user_message(self):
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "First question"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Second question"},
        ]
        self.assertEqual(
            executor._build_prompt(messages, resume_session=True),
            "Second question",
        )

    def test_skill_invocation_args_reach_the_prompt_intact(self):
        """A skill's slash-command args, such as a project brief, reach Claude as typed."""
        from omnigent.spec.types import SkillSpec
        from omnigent.tools.builtins.load_skill import format_skill_meta_text

        executor = self._make_executor()
        brief = "Triage support escalations.\nAsk me for the repos."
        skill = SkillSpec(name="setup-project", description="Set up.", content="Draft it.")
        meta_text = format_skill_meta_text(skill, brief)
        self.assertIn(f"<user_request>\n{brief}\n</user_request>", meta_text)
        # The runner gets the skill's meta text as the user message's only block.
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi"},
            {"role": "user", "content": [{"type": "input_text", "text": meta_text}]},
        ]
        for resume_session in (False, True):
            with self.subTest(resume_session=resume_session):
                prompt = executor._build_prompt(messages, resume_session=resume_session)
                self.assertEqual(prompt[-1], {"type": "text", "text": meta_text})

    def test_tool_history_replays_only_into_a_fresh_session(self):
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "Weather in SF?"},
            {"role": "tool_call", "content": {"tool": "weather", "args": {"city": "SF"}}},
            {"role": "tool_result", "content": "SF: 61F"},
            {"role": "assistant", "content": "61F."},
            {"role": "user", "content": "Warmer than NYC?"},
            {"role": "tool_call", "content": {"tool": "weather", "args": {"city": "NYC"}}},
        ]
        self.assertTrue(executor.replays_tool_history())
        fresh = executor._build_prompt(messages, resume_session=False)
        self.assertIn('tool call: {"tool": "weather", "args": {"city": "SF"}}', fresh)
        self.assertIn("tool result: SF: 61F", fresh)
        self.assertIn('tool call: {"tool": "weather", "args": {"city": "NYC"}}', fresh)
        self.assertEqual(fresh.count("Warmer than NYC?"), 1)
        self.assertEqual(executor._build_prompt(messages, resume_session=True), "Warmer than NYC?")

    def test_resumed_session_compact_is_a_separate_prompt(self):
        from omnigent.server.message_sender import runner_message_content

        executor = self._make_executor()
        for compact_content in (
            "/compact",
            [{"type": "text", "text": "/compact"}],
            [{"type": "input_text", "text": "/compact"}],
            # What a Factory session sends live and replays: the sender line must not
            # turn the command into an ordinary prompt.
            runner_message_content(
                [{"type": "input_text", "text": "/compact"}], "bob@example.com", "claude-sdk"
            ),
        ):
            with self.subTest(content=compact_content):
                # The runner dispatches pending input before the compact control.
                messages = [
                    {"role": "user", "content": "previous input"},
                    {"role": "user", "content": compact_content},
                ]
                compact_prompt = executor._build_prompt(messages, resume_session=True)
                self.assertEqual(compact_prompt, "/compact")
                messages.extend(
                    [
                        {"role": "user", "content": "next input"},
                        {"role": "user", "content": "another queued input"},
                    ]
                )
                self.assertEqual(
                    executor._build_prompt(messages, resume_session=True),
                    "next input\n\nanother queued input",
                )

    def test_resumed_session_rejects_non_object_content_blocks(self):
        with self.assertRaisesRegex(ValueError, "Anthropic content blocks must be objects"):
            self._make_executor()._build_prompt(
                [{"role": "user", "content": ["/compact"]}], resume_session=True
            )

    def test_resumed_session_trailing_run_stops_at_assistant(self):
        """Only the trailing run of user messages (after the last non-user) is sent."""
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "old one"},
            {"role": "user", "content": "old two"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "new one"},
            {"role": "user", "content": "new two"},
        ]
        prompt = executor._build_prompt(messages, resume_session=True)
        self.assertIn("new one", prompt)
        self.assertIn("new two", prompt)
        self.assertNotIn("old one", prompt)
        self.assertNotIn("old two", prompt)

    def test_resumed_session_trailing_run_starts_at_interruption_marker(self):
        """A kept session already saw the interrupted request; send a pending marker onward."""
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "Write a long essay."},
            {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
            {"role": "user", "content": "Summarize instead."},
        ]
        prompt = executor._build_prompt(messages, resume_session=True, after_interrupt=True)
        self.assertEqual(prompt, f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead.")
        prompt = executor._build_prompt(messages, resume_session=True)
        self.assertEqual(prompt, "Summarize instead.")

    def test_resumed_session_multimodal_trailing_run_preserves_blocks(self):
        """A multimodal message in the trailing run keeps structured blocks for all."""
        executor = self._make_executor()
        messages = [
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "describe this"},
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,aGVsbG8=",
                    },
                    {"type": "input_text", "text": "and this too"},
                ],
            },
        ]
        prompt = executor._build_prompt(messages, resume_session=True)
        self.assertIsInstance(prompt, list)
        types = [b.get("type") for b in prompt]
        self.assertIn("image", types)
        joined = " ".join(b.get("text", "") for b in prompt if b.get("type") == "text")
        self.assertIn("describe this", joined)
        self.assertIn("and this too", joined)

    def test_empty_messages(self):
        executor = self._make_executor()
        self.assertEqual(executor._build_prompt([], resume_session=False), "")

    def test_no_user_messages(self):
        executor = self._make_executor()
        messages = [{"role": "assistant", "content": "Hello"}]
        self.assertEqual(executor._build_prompt(messages, resume_session=False), "")

    def test_dict_content_converted(self):
        executor = self._make_executor()
        messages = [{"role": "user", "content": {"key": "value"}}]
        self.assertIn("key", executor._build_prompt(messages, resume_session=False))

    def test_fresh_session_with_history_serializes_context(self):
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "The secret codeword is ZEBRA-99."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Summarize our conversation."},
        ]
        prompt = executor._build_prompt(messages, resume_session=False)
        self.assertIn("Conversation so far:", prompt)
        self.assertIn("ZEBRA-99", prompt)
        self.assertIn("Summarize our conversation.", prompt)

    def test_history_unresolved_file_id_becomes_visible_marker(self):
        # A prior-turn attachment the content resolver never inlined must
        # not be serialized as raw block JSON — the model reads that as if
        # the attachment were present and hallucinates its content.
        executor = self._make_executor()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_image", "file_id": "file_img", "filename": "photo.png"},
                    {"type": "input_text", "text": "look at this image"},
                ],
            },
            {"role": "assistant", "content": "A photo."},
            {"role": "user", "content": "What did I show you?"},
        ]
        prompt = executor._build_prompt(messages, resume_session=False)
        self.assertIn("[Attachment photo.png could not be loaded]", prompt)
        self.assertNotIn("file_id", prompt)
        self.assertIn("look at this image", prompt)

    def _text_of(self, prompt):
        """Join the text blocks of a structured prompt for framing assertions."""
        return "\n".join(block["text"] for block in prompt if block.get("type") == "text")

    def test_cold_reload_replays_historical_image_as_structured_block(self):
        # A restarted/fresh SDK client must be able to *look at* an image from
        # an earlier turn. Flattening it into a text marker leaves the model
        # describing an attachment it cannot see.
        executor = self._make_executor()
        image_payload = base64.b64encode(b"synthetic png bytes").decode("ascii")
        image_data_uri = f"data:image/png;base64,{image_payload}"
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": image_data_uri,
                        "filename": "screenshot.png",
                    },
                    {"type": "input_text", "text": "What is shown here?"},
                ],
            },
            {"role": "assistant", "content": "It shows a test image."},
            {"role": "user", "content": "Summarize our conversation."},
        ]

        prompt = executor._build_prompt(messages, resume_session=False)

        self.assertIsInstance(prompt, list)
        images = [block for block in prompt if block.get("type") == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(
            images[0]["source"],
            {"type": "base64", "media_type": "image/png", "data": image_payload},
        )
        # The bytes travel as a structured block, never as prompt text.
        text = self._text_of(prompt)
        self.assertNotIn(image_payload, text)
        self.assertNotIn("data:", text)
        # Framing and ordering survive around the replayed image.
        self.assertIn("Conversation so far:", text)
        self.assertIn("What is shown here?", text)
        self.assertIn("Respond to the latest user message", text)
        self.assertIn("Summarize our conversation.", text)

    def test_cold_reload_replays_historical_file_as_structured_document(self):
        # The same fidelity requirement applies to non-image attachments: a
        # resolved PDF must reach the SDK as a document block, not a marker.
        executor = self._make_executor()
        file_payload = base64.b64encode(b"synthetic pdf bytes").decode("ascii")
        file_data_uri = f"data:application/pdf;base64,{file_payload}"
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "file_data": file_data_uri,
                        "filename": "doc.pdf",
                    },
                    {"type": "input_text", "text": "What does this document say?"},
                ],
            },
            {"role": "assistant", "content": "It is a test document."},
            {"role": "user", "content": "Summarize our conversation."},
        ]

        prompt = executor._build_prompt(messages, resume_session=False)

        self.assertIsInstance(prompt, list)
        documents = [block for block in prompt if block.get("type") == "document"]
        self.assertEqual(len(documents), 1)
        self.assertEqual(
            documents[0]["source"],
            {"type": "base64", "media_type": "application/pdf", "data": file_payload},
        )
        text = self._text_of(prompt)
        self.assertNotIn(file_payload, text)
        self.assertIn("What does this document say?", text)

    def test_cold_reload_keeps_unresolved_history_attachment_visible(self):
        # A resolved and an unresolved attachment in the same history: the
        # resolved one becomes real bytes, the unresolved one must still say
        # so out loud rather than vanish from the structured prompt.
        executor = self._make_executor()
        image_payload = base64.b64encode(b"synthetic png bytes").decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": f"data:image/png;base64,{image_payload}",
                        "filename": "resolved.png",
                    },
                    {
                        "type": "input_image",
                        "file_id": "file_missing",
                        "filename": "lost.png",
                    },
                    {"type": "input_text", "text": "two attachments"},
                ],
            },
            {"role": "assistant", "content": "Noted."},
            {"role": "user", "content": "What did I send?"},
        ]

        prompt = executor._build_prompt(messages, resume_session=False)

        self.assertIsInstance(prompt, list)
        self.assertEqual(len([b for b in prompt if b.get("type") == "image"]), 1)
        text = self._text_of(prompt)
        self.assertIn("[Attachment lost.png could not be loaded]", text)
        self.assertNotIn("file_id", text)
        self.assertIn("two attachments", text)

    def test_historical_image_source_block_is_replaced_with_compact_placeholder(self):
        # The ``Read`` tool returns an image file as an Anthropic content block
        # ``{"type": "image", "source": {"type": "base64", ...}}`` — raw base64
        # with no ``data:`` URI prefix. Redaction must catch this shape too, or a
        # replayed image tool result flattens hundreds of KB into prompt text.
        from omnigent.inner.claude_sdk_executor import _render_prior_content_blocks

        image_payload = base64.b64encode(b"synthetic png bytes").decode("ascii")
        content = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": image_payload,
                },
            }
        ]

        rendered = self._text_of(_render_prior_content_blocks(content))

        self.assertNotIn(image_payload, rendered)
        self.assertIn(
            f"[image: image/png, {len(image_payload)} base64 chars]",
            rendered,
        )

    def test_budgeted_fresh_replay_keeps_the_newest_history(self):
        executor = self._make_executor()
        messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]

        prompt = executor._build_prompt(messages, resume_session=False, history_token_budget=2_100)

        marker = "[Earlier messages omitted to fit the model's context window: 2.]"
        self.assertNotIn("turn-0", prompt)
        self.assertNotIn("turn-1", prompt)
        self.assertLess(prompt.index("Conversation so far:"), prompt.index(marker))
        self.assertLess(prompt.index(marker), prompt.index("user: turn-2"))
        self.assertLess(prompt.index("user: turn-2"), prompt.index("assistant: turn-3"))
        self.assertTrue(prompt.endswith("user: What next?"))

    def test_budgeted_fresh_replay_always_sends_the_latest_user_message(self):
        executor = self._make_executor()
        messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]

        prompt = executor._build_prompt(messages, resume_session=False, history_token_budget=0)

        self.assertIn("[Earlier messages omitted to fit the model's context window: 4.]", prompt)
        self.assertNotIn("turn-", prompt)
        self.assertTrue(prompt.endswith("user: What next?"))

    def test_budgeted_fresh_replay_never_keeps_a_tool_result_without_its_call(self):
        executor = self._make_executor()
        messages = [
            {"role": "user", "content": "Look up the release notes."},
            {
                "role": "tool_call",
                "content": {
                    "tool": "read_file",
                    "args": {"path": "NOTES.md", "query": "x" * 3_000},
                },
                "metadata": {"call_id": "call-notes"},
            },
            {
                "role": "tool_result",
                "content": "release notes body",
                "metadata": {"call_id": "call-notes"},
            },
            {"role": "assistant", "content": "Found them."},
            {"role": "user", "content": "What next?"},
        ]

        prompt = executor._build_prompt(messages, resume_session=False, history_token_budget=200)

        self.assertIn("[Earlier messages omitted to fit the model's context window: 3.]", prompt)
        self.assertNotIn("release notes body", prompt)
        self.assertIn("assistant: Found them.", prompt)

    def test_budgeted_replay_counts_an_image_by_estimate_not_encoded_size(self):
        executor = self._make_executor()
        image_payload = base64.b64encode(b"\0" * 300_000).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_image", "image_url": f"data:image/png;base64,{image_payload}"},
                    {"type": "input_text", "text": "Keep this image."},
                ],
            },
            {"role": "assistant", "content": "Kept."},
            {"role": "user", "content": "What next?"},
        ]

        prompt = executor._build_prompt(messages, resume_session=False, history_token_budget=2_100)

        self.assertEqual(len([block for block in prompt if block.get("type") == "image"]), 1)
        text = self._text_of(prompt)
        self.assertIn("Keep this image.", text)
        self.assertNotIn("omitted", text)

    def test_budgeted_replay_counts_a_pdf_by_its_encoded_size(self):
        executor = self._make_executor()
        pdf_payload = base64.b64encode(b"%PDF-1.7" + b"\0" * 300_000).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "file_data": f"data:application/pdf;base64,{pdf_payload}",
                    },
                    {"type": "input_text", "text": "Read this report."},
                ],
            },
            {"role": "assistant", "content": "Read."},
            {"role": "user", "content": "What next?"},
        ]

        prompt = executor._build_prompt(
            messages, resume_session=False, history_token_budget=100_000
        )

        self.assertIsInstance(prompt, str)
        self.assertIn("[Earlier messages omitted to fit the model's context window: 1.]", prompt)
        self.assertNotIn("Read this report.", prompt)
        self.assertIn("assistant: Read.", prompt)


# ---------------------------------------------------------------------------
# Tests: Workspace delivery of large text uploads
# ---------------------------------------------------------------------------

# With this declared window a message's text uploads may inline 3,000 bytes.
_SMALL_WINDOW = 4_000
_SMALL_WINDOW_BUDGET = 3_000


def _file_tool(name: str) -> dict:
    return {"name": name, "description": name, "parameters": {"type": "object"}}


_READ_TOOLS = [_file_tool("sys_os_read")]


def _csv_bytes(size: int) -> bytes:
    """16-byte CSV rows cut to exactly *size* bytes."""
    rows = b"".join(b"row-%05d,value\n" % index for index in range(size // 16 + 1))
    return rows[:size]


def _text_upload(raw: bytes, filename: str = "export.csv") -> dict:
    payload = base64.b64encode(raw).decode("ascii")
    return {
        "type": "input_file",
        "file_data": f"data:text/plain;base64,{payload}",
        "filename": filename,
    }


def _workspace_executor(workspace: Path | None, sandbox=None):
    """An executor whose file tools run in *sandbox*, unsandboxed by default."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    cwd = str(workspace) if workspace is not None else None
    os_env = OSEnvSpec(type="caller_process", cwd=cwd, sandbox=OSEnvSandboxSpec(type="none"))
    with patch("omnigent.inner.claude_sdk_executor._find_system_claude", return_value=None):
        executor = ClaudeSDKExecutor(cwd=cwd, context_window=_SMALL_WINDOW, os_env=os_env)
    if sandbox is not None:
        # Delivery reads the policy only; this skips host-specific CLI confinement.
        executor._os_env_spec = OSEnvSpec(type="caller_process", cwd=cwd, sandbox=sandbox)
    return executor


def _scripted_sdk(sent: list[dict]):
    """An SDK stand-in recording every content block a turn sends."""

    class _FakeSDK(_sdk_types(), _SDKTools):
        class ClaudeSDKClient(_SDKClient):
            async def query(self, prompt, session_id="default"):
                if isinstance(prompt, str):
                    sent.append({"type": "text", "text": prompt})
                    return
                async for message in prompt:
                    sent.extend(message["message"]["content"])

            async def receive_response(self):
                result = _FakeSDK.ResultMessage()
                result.session_id, result.result = "claude-session", "done"
                yield result

    return _FakeSDK


async def _sent_prompt_blocks(executor, messages: list[dict], tools=_READ_TOOLS) -> list[dict]:
    """Run one turn through a scripted SDK and return the content blocks it sent."""
    sent: list[dict] = []
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_scripted_sdk(sent)):
        [event async for event in executor.run_turn(messages, tools, "")]
    return sent


def _prompt_text(blocks: list[dict]) -> str:
    return "\n".join(block["text"] for block in blocks if block.get("type") == "text")


def _user_turn(*content: dict, session_id: str = "conv_upload") -> dict:
    return {"role": "user", "content": list(content), "session_id": session_id}


async def test_large_text_upload_reaches_the_model_as_a_workspace_file(tmp_path: Path) -> None:
    """The prompt carries a reference line, and sys_os_read pages through the file."""
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner.tool_dispatch import _execute_os_env_tool
    from omnigent.spec.types import AgentSpec

    raw = _csv_bytes(_SMALL_WINDOW_BUDGET + 1)
    messages = [_user_turn(_text_upload(raw), {"type": "input_text", "text": "Summarize it."})]

    sent = await _sent_prompt_blocks(_workspace_executor(tmp_path), messages)

    stored = tmp_path / ".omnigent" / "uploads" / "export.csv"
    assert stored.read_bytes() == raw
    assert [block["type"] for block in sent] == ["text", "text"]
    text = _prompt_text(sent)
    assert f"[Attached: {stored}]" in text
    assert f"export.csv (text/plain, {len(raw):,} bytes, 188 lines)" in text
    assert "using offset and limit" in text
    assert "row-00001" not in text
    assert "Summarize it." in text
    # The unsandboxed environment still confines file tools to the workspace.
    os_env = OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    read = json.loads(
        await _execute_os_env_tool(
            "sys_os_read",
            {"path": str(stored), "offset": 2, "limit": 1},
            agent_spec=AgentSpec(spec_version=1, os_env=os_env),
            conversation_id="conv_upload",
            runner_workspace=tmp_path,
        )
    )
    assert read["content"] == "row-00001,value\n"


async def test_history_reload_replays_the_reference_line(tmp_path: Path) -> None:
    """A restarted client replays the same workspace path, never the upload's bytes."""
    raw = _csv_bytes(_SMALL_WINDOW_BUDGET * 2)
    first_turn = _user_turn(_text_upload(raw), {"type": "input_text", "text": "Load this."})
    first = _prompt_text(await _sent_prompt_blocks(_workspace_executor(tmp_path), [first_turn]))
    history = [
        first_turn,
        {"role": "assistant", "content": "Loaded."},
        _user_turn({"type": "input_text", "text": "Count the rows."}),
    ]

    replay = _prompt_text(await _sent_prompt_blocks(_workspace_executor(tmp_path), history))

    reference = f"[Attached: {tmp_path / '.omnigent' / 'uploads' / 'export.csv'}]"
    assert reference in first
    assert reference in replay
    assert "Conversation so far:" in replay
    assert "row-00001" not in replay
    assert sorted(path.name for path in (tmp_path / ".omnigent" / "uploads").iterdir()) == [
        ".gitignore",
        "export.csv",
    ]


async def test_resumed_client_delivers_only_the_new_upload(tmp_path: Path) -> None:
    """A live client is sent only the latest upload, so history is not rewritten."""
    executor = _workspace_executor(tmp_path)
    first_turn = _user_turn(_text_upload(_csv_bytes(_SMALL_WINDOW_BUDGET + 1), "first.csv"))
    history = [
        first_turn,
        {"role": "assistant", "content": "Read."},
        _user_turn(_text_upload(_csv_bytes(_SMALL_WINDOW_BUDGET + 1), "second.csv")),
    ]
    sent: list[dict] = []
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_scripted_sdk(sent)):
        [event async for event in executor.run_turn([first_turn], _READ_TOOLS, "")]
        (tmp_path / ".omnigent" / "uploads" / "first.csv").unlink()
        sent.clear()
        [event async for event in executor.run_turn(history, _READ_TOOLS, "")]

    assert "second.csv" in _prompt_text(sent)
    assert "first.csv" not in _prompt_text(sent)
    assert sorted(path.name for path in (tmp_path / ".omnigent" / "uploads").iterdir()) == [
        ".gitignore",
        "second.csv",
    ]


async def test_resumed_client_delivers_an_upload_sent_after_tool_history(tmp_path: Path) -> None:
    """Tool items left by a failed turn don't hide earlier new input from delivery."""
    executor = _workspace_executor(tmp_path)
    history = [
        _user_turn({"type": "input_text", "text": "Start."}),
        {"role": "assistant", "content": "Started."},
        _user_turn(_text_upload(_csv_bytes(_SMALL_WINDOW_BUDGET + 1))),
        {"role": "tool_call", "content": {"tool": "sys_os_shell", "args": {}}},
        {"role": "tool_result", "content": "failed"},
        _user_turn({"type": "input_text", "text": "Try again."}),
    ]
    sent: list[dict] = []
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_scripted_sdk(sent)):
        [event async for event in executor.run_turn(history[:2], _READ_TOOLS, "")]
        sent.clear()
        [event async for event in executor.run_turn(history, _READ_TOOLS, "")]

    text = _prompt_text(sent)
    assert [block["type"] for block in sent] == ["text"]
    assert "[Attached: " in text
    assert "Try again." in text
    assert "row-00001" not in text


async def test_uploads_within_budget_and_non_text_uploads_stay_inline(tmp_path: Path) -> None:
    """Small text, images, PDFs and filesystem-delivered files keep their delivery."""
    large = base64.b64encode(b"\0" * (_SMALL_WINDOW_BUDGET * 2)).decode("ascii")
    messages = [
        _user_turn(
            _text_upload(_csv_bytes(_SMALL_WINDOW_BUDGET)),
            {"type": "input_image", "image_url": f"data:image/png;base64,{large}"},
            {"type": "input_file", "file_data": f"data:application/pdf;base64,{large}"},
            _text_upload(_csv_bytes(_SMALL_WINDOW_BUDGET * 2), "report.docx"),
        ),
    ]

    sent = await _sent_prompt_blocks(_workspace_executor(tmp_path), messages)

    assert [block["type"] for block in sent] == ["document", "image", "document", "document"]
    assert sent[0]["source"]["data"] == _csv_bytes(_SMALL_WINDOW_BUDGET).decode()
    assert not (tmp_path / ".omnigent").exists()


# Elsewhere the platform default sandbox doesn't mask workspace dot-entries.
_POSIX_DEFAULT_SANDBOX = pytest.mark.skipif(os.name == "nt", reason="POSIX sandbox default")


@pytest.mark.parametrize(
    "unreachable",
    [
        "no-read-tool",
        "no-workspace",
        "copy-on-write",
        "blocked-mcp",
        "bwrap-hides-dot-dirs",
        "seatbelt-hides-dot-dirs",
        pytest.param("platform-default-sandbox", marks=_POSIX_DEFAULT_SANDBOX),
        pytest.param("no-os-env", marks=_POSIX_DEFAULT_SANDBOX),
        "foreign-gitignore",
        "no-safe-writer",
    ],
)
async def test_large_text_upload_stays_inline_when_the_agent_cannot_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreachable: str
) -> None:
    """Without sys_os_read rooted at a workspace that sees the file, nothing is moved."""
    from omnigent.inner.datamodel import OSEnvSandboxSpec, WritePathSpec

    raw = _csv_bytes(_SMALL_WINDOW_BUDGET + 1)
    sandbox = {
        "copy-on-write": OSEnvSandboxSpec(
            type="linux_bwrap",
            write_paths=[WritePathSpec(".", copy_on_write=True)],
            cwd_allow_hidden=["*"],
        ),
        # Default hidden-dir settings mask .omnigent from sandboxed file tools.
        "bwrap-hides-dot-dirs": OSEnvSandboxSpec(type="linux_bwrap", write_paths=["."]),
        "seatbelt-hides-dot-dirs": OSEnvSandboxSpec(
            type="darwin_seatbelt", write_paths=["."], cwd_allow_hidden=[".venv", ".git"]
        ),
    }.get(unreachable)
    executor = _workspace_executor(
        None if unreachable == "no-workspace" else tmp_path, sandbox=sandbox
    )
    if unreachable == "platform-default-sandbox":
        executor._os_env_spec.sandbox = None
    elif unreachable == "no-os-env":
        # The runner then dispatches file tools in the platform-default sandbox.
        executor._os_env_spec = None
    elif unreachable == "foreign-gitignore":
        # Without our ignore rule the upload could be committed, so it isn't written.
        (tmp_path / ".omnigent" / "uploads").mkdir(parents=True)
        (tmp_path / ".omnigent" / "uploads" / ".gitignore").write_text("*.log\n")
    elif unreachable == "no-safe-writer":
        # Windows has no no-follow open flags to write the upload safely with.
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    tools = [] if unreachable == "no-read-tool" else _READ_TOOLS

    # An enterprise MCP config without the managed relay keeps Omnigent tools away.
    with (
        patch(
            "omnigent.onboarding.ambient.claude_code_managed_mcp_present",
            return_value=unreachable == "blocked-mcp",
        ),
        patch(
            "omnigent.harnesses.claude_native.bridge.managed_mcp_relay_configured",
            return_value=False,
        ),
    ):
        sent = await _sent_prompt_blocks(executor, [_user_turn(_text_upload(raw))], tools)

    assert [block["type"] for block in sent] == ["document"]
    assert not (tmp_path / ".omnigent" / "uploads" / "export.csv").exists()
    # Every other case is refused before any folder is created.
    assert (tmp_path / ".omnigent").exists() == (unreachable == "foreign-gitignore")


@pytest.mark.parametrize("allow_hidden", [[".venv", ".omnigent"], ["*"]])
async def test_large_text_upload_reaches_a_sandbox_that_shows_the_uploads_folder(
    tmp_path: Path, allow_hidden: list[str]
) -> None:
    """A sandbox allowing the uploads folder through gets the reference line."""
    from omnigent.inner.datamodel import OSEnvSandboxSpec

    sandbox = OSEnvSandboxSpec(
        type="linux_bwrap", write_paths=["."], cwd_allow_hidden=allow_hidden
    )
    raw = _csv_bytes(_SMALL_WINDOW_BUDGET + 1)

    sent = await _sent_prompt_blocks(
        _workspace_executor(tmp_path, sandbox=sandbox), [_user_turn(_text_upload(raw))]
    )

    stored = tmp_path / ".omnigent" / "uploads" / "export.csv"
    assert stored.read_bytes() == raw
    assert f"[Attached: {stored}]" in _prompt_text(sent)


@pytest.mark.parametrize(
    ("context_window", "budget"),
    [(_SMALL_WINDOW, _SMALL_WINDOW_BUDGET), (200_000, 150_000), (1_000_000, 512 * 1024)],
)
def test_text_upload_budget_follows_the_window_up_to_the_cap(
    context_window: int, budget: int
) -> None:
    from omnigent.inner.claude_sdk_executor import _text_upload_budget_bytes

    assert _text_upload_budget_bytes(context_window) == budget


def _deliver(tmp_path: Path, content: list[dict], budget: int = 1_000, has_shell=False):
    from omnigent.inner.claude_sdk_executor import _deliver_text_uploads, _UploadReaders

    readers = _UploadReaders(tmp_path, has_shell=has_shell)
    [message] = _deliver_text_uploads([{"role": "user", "content": content}], budget, readers)
    return message["content"]


@pytest.mark.parametrize(
    ("sizes", "block_types"),
    [
        ((1_000,), ["input_file"]),
        ((1_001,), ["input_text"]),
        ((600, 400), ["input_file", "input_file"]),
        ((600, 401), ["input_file", "input_text"]),
    ],
    ids=["at-budget", "over-budget", "together-at-budget", "together-over-budget"],
)
def test_text_upload_budget_boundary(
    tmp_path: Path, sizes: tuple[int, ...], block_types: list[str]
) -> None:
    content = [_text_upload(_csv_bytes(size), f"part{i}.csv") for i, size in enumerate(sizes)]

    delivered = _deliver(tmp_path, content)

    assert [block["type"] for block in delivered] == block_types


def test_non_utf8_text_upload_is_written_as_the_text_the_model_would_read(
    tmp_path: Path,
) -> None:
    raw = b"caf\xe9,\n" * 300

    _deliver(tmp_path, [_text_upload(raw)])

    stored = (tmp_path / ".omnigent" / "uploads" / "export.csv").read_bytes()
    assert stored == raw.decode("utf-8", errors="replace").encode("utf-8")


@pytest.mark.parametrize(
    ("has_shell", "block_type"), [(False, "input_file"), (True, "input_text")]
)
def test_single_line_upload_needs_a_shell_to_be_read_in_parts(
    tmp_path: Path, has_shell: bool, block_type: str
) -> None:
    """sys_os_read returns whole lines, so one huge line is read through the shell."""
    [block] = _deliver(tmp_path, [_text_upload(b"x" * 1_001)], has_shell=has_shell)

    assert block["type"] == block_type
    if has_shell:
        assert "sys_os_shell" in block["text"]


def test_upload_with_nul_bytes_stays_inline(tmp_path: Path) -> None:
    """The file reader shows no text for a file holding NUL bytes."""
    upload = _text_upload(_csv_bytes(1_001) + b"\0")

    assert _deliver(tmp_path, [upload], has_shell=True) == [upload]


@pytest.mark.parametrize("filename", ["../x\x00]" + "y" * 300, "x\ud800.csv"])
def test_upload_with_unsafe_filename_is_delivered_under_a_safe_name(
    tmp_path: Path, filename: str
) -> None:
    [block] = _deliver(tmp_path, [_text_upload(_csv_bytes(1_001), filename)])

    [stored] = (tmp_path / ".omnigent" / "uploads").glob("x*")
    assert len(stored.name.encode()) <= 200
    assert f"[Attached: {stored}]" in block["text"]
    assert "\x00" not in block["text"]


# ---------------------------------------------------------------------------
# Tests: Constructor and properties
# ---------------------------------------------------------------------------


class TestConstructor(unittest.TestCase):
    def test_default_values(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.spec.types import RetryPolicy

        with (
            patch.dict("os.environ"),
            patch("omnigent.inner.claude_sdk_executor._find_system_claude", return_value=None),
        ):
            os.environ.pop("OMNIGENT_CLAUDE_CODE_ENTRYPOINT", None)
            executor = ClaudeSDKExecutor()
        self.assertFalse(executor._os_env)
        self.assertIsNone(executor._os_env_spec)
        self.assertIsNone(executor._cwd)
        self.assertIsNone(executor._model_override)
        self.assertEqual(executor._permission_mode, "auto")
        self.assertIsNone(executor._tool_executor)
        self.assertEqual(executor._clients, {})
        self.assertEqual(executor._crashed_sessions, {})
        self.assertFalse(executor._gateway)
        # _extra_env carries Tool Search plus the default RetryPolicy's CLI env.
        self.assertEqual(
            executor._extra_env,
            {
                "ENABLE_TOOL_SEARCH": "true",
                **RetryPolicy().claude_cli.env(),
            },
        )

    def test_os_env_spec_with_no_sandbox_keeps_native_tools_enabled(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
        from omnigent.inner.sandbox import HarnessSandboxValidationError

        for declared_cwd, selected_cwd, expected_cwd in (
            (None, None, None),
            ("/tmp/work", None, "/tmp/work"),
            ("/tmp/work", "/tmp/selected", "/tmp/selected"),
        ):
            with self.subTest(declared_cwd=declared_cwd, selected_cwd=selected_cwd):
                executor = ClaudeSDKExecutor(
                    cwd=selected_cwd,
                    os_env=OSEnvSpec(
                        type="caller_process",
                        cwd=declared_cwd,
                        sandbox=OSEnvSandboxSpec(type="none"),
                    ),
                )
                self.assertTrue(executor._os_env)
                self.assertIsNotNone(executor._os_env_spec)
                self.assertEqual(executor._cwd, expected_cwd)

        # The SDK may select its own CLI; policy refusal must not depend on installation.
        for cli_path in (None, "/usr/bin/claude"):
            for reason in (None, "none_network", "fork"):
                with (
                    self.subTest(cli_path=cli_path, reason=reason),
                    patch(
                        "omnigent.inner.claude_sdk_executor._find_system_claude",
                        return_value=cli_path,
                    ),
                ):
                    spec = OSEnvSpec(
                        fork=reason == "fork",
                        sandbox=OSEnvSandboxSpec(
                            type="none", allow_network=reason != "none_network"
                        ),
                    )
                    if reason is None:
                        executor = ClaudeSDKExecutor(os_env=spec)
                        self.assertTrue(executor._os_env)
                        self.assertEqual(executor._cli_path, cli_path)
                    else:
                        with self.assertRaises(HarnessSandboxValidationError) as failure:
                            ClaudeSDKExecutor(os_env=spec)
                        self.assertEqual(failure.exception.reason, reason)

    def test_os_env_spec_wraps_cli_and_enables_native_tools(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, PreparedClaudeCli
        from omnigent.inner.datamodel import OSEnvSpec

        for declared_cwd, selected_cwd, prepared_cwd, expected_cwd in (
            ("/tmp/work", None, "/tmp/work", "/tmp/work"),
            ("./project", "/tmp/work", "/tmp/work/project", "/tmp/work/project"),
        ):
            spec = OSEnvSpec(type="caller_process", cwd=declared_cwd)
            with (
                self.subTest(selected_cwd=selected_cwd, prepared_cwd=prepared_cwd),
                patch.dict(os.environ, {"OMNIGENT_RUNNER_WORKSPACE": "/tmp/work"}),
                patch(
                    "omnigent.inner.claude_sdk_executor._find_system_claude",
                    return_value="/usr/bin/claude",
                ),
                patch(
                    "omnigent.inner.claude_sdk_executor.prepare_claude_cli_path",
                    return_value=PreparedClaudeCli(
                        cli_path="/tmp/omnigent-claude-wrapper",
                        enable_native_tools=True,
                        cwd=prepared_cwd,
                    ),
                ) as prepare,
            ):
                executor = ClaudeSDKExecutor(cwd=selected_cwd, os_env=spec)

                self.assertEqual(prepare.call_args.args, ("/usr/bin/claude", spec))
                self.assertEqual(
                    prepare.call_args.kwargs["cwd"], str(Path(expected_cwd).resolve(strict=False))
                )
                self.assertTrue(executor._os_env)
                self.assertEqual(executor._os_env_spec, spec)
                self.assertEqual(executor._cli_path, "/tmp/omnigent-claude-wrapper")
                self.assertEqual(
                    executor._cwd, prepared_cwd or str(Path(expected_cwd).resolve(strict=False))
                )
                self.assertEqual(executor._cli_sandbox_cwd, prepared_cwd)

    def test_prepare_claude_cli_path_adds_internal_roots_to_read_allowlist(self):
        from omnigent.inner.claude_sdk_executor import prepare_claude_cli_path
        from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
        from omnigent.inner.sandbox import SandboxPolicy

        captured: dict[str, SandboxPolicy] = {}

        def _capture_launcher(_path: str, sandbox: SandboxPolicy, *, cwd: str) -> str:
            captured["sandbox"] = sandbox
            return "/tmp/launcher"

        spec = OSEnvSpec(
            type="caller_process",
            cwd="/tmp/work",
            sandbox=OSEnvSandboxSpec(
                type="linux_bwrap",
                read_paths=["."],
                write_paths=["."],
                allow_network=True,
            ),
        )

        with (
            patch(
                "omnigent.inner.claude_sdk_executor.resolve_sandbox",
                return_value=SandboxPolicy(
                    backend_type="linux_bwrap",
                    active=True,
                    read_roots=[Path("/tmp/work")],
                    write_roots=[Path("/tmp/work")],
                    write_files=[Path("/dev/null")],
                    allow_network=True,
                ),
            ),
            patch(
                "omnigent.inner.claude_sdk_executor._claude_internal_write_roots",
                return_value=[Path("/home/test/.claude/sessions")],
            ),
            patch(
                "omnigent.inner.claude_sdk_executor._claude_internal_write_files",
                return_value=[],
            ),
            patch(
                "omnigent.inner.claude_sdk_executor.create_exec_launcher",
                side_effect=_capture_launcher,
            ),
        ):
            prepared = prepare_claude_cli_path("/usr/bin/claude", spec)

        self.assertEqual(prepared.cli_path, "/tmp/launcher")
        self.assertTrue(prepared.enable_native_tools)
        # Sandbox helpers call ``.resolve(strict=False)``, which on
        # macOS rewrites ``/home`` → ``/System/Volumes/Data/home``.
        # Compare against the resolved form so the assertion is stable
        # across platforms.
        expected = Path("/home/test/.claude/sessions").resolve(strict=False)
        self.assertIn(expected, captured["sandbox"].read_roots)

    def test_default_process_sandbox_wraps_cli_without_enabling_native_tools(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, PreparedClaudeCli

        with (
            patch(
                "omnigent.inner.claude_sdk_executor._find_system_claude",
                return_value="/usr/bin/claude",
            ),
            patch(
                "omnigent.inner.claude_sdk_executor.prepare_tight_cli_process",
                return_value=PreparedClaudeCli(
                    cli_path="/tmp/omnigent-claude-tight-wrapper",
                    enable_native_tools=False,
                    cwd="/tmp/example-workspace",
                ),
            ),
        ):
            executor = ClaudeSDKExecutor()

        self.assertFalse(executor._os_env)
        self.assertIsNone(executor._os_env_spec)
        self.assertEqual(
            executor._cli_path,
            "/tmp/omnigent-claude-tight-wrapper",
        )
        self.assertEqual(executor._cwd, "/tmp/example-workspace")
        self.assertEqual(executor._cli_sandbox_cwd, "/tmp/example-workspace")

    def test_model_override(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        executor = ClaudeSDKExecutor(model="claude-haiku-4-5-20251001")
        self.assertEqual(executor._model_override, "claude-haiku-4-5-20251001")

    def test_supports_streaming(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        self.assertTrue(ClaudeSDKExecutor().supports_streaming())

    def test_supports_tool_calling(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        self.assertTrue(ClaudeSDKExecutor().supports_tool_calling())

    def test_databricks_flag_with_profile(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ),
        ):
            executor = ClaudeSDKExecutor(gateway=True)
            self.assertTrue(executor._gateway)
            self.assertEqual(
                executor._extra_env["ANTHROPIC_BASE_URL"],
                "https://example.cloud.databricks.com/ai-gateway/anthropic",
            )
            self.assertEqual(executor._extra_env["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"], "900000")
            self.assertIn(
                'databricks auth token --host "https://example.cloud.databricks.com"',
                executor._extra_env["OMNIGENT_CLAUDE_API_KEY_HELPER"],
            )
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", executor._extra_env)

    def test_databricks_explicit_profile_selects_by_profile(self):
        """An explicit ``databricks_profile`` makes the token helper select
        the bearer by ``--profile`` (unambiguous), not ``--host``.

        Two ``~/.databrickscfg`` profiles can share one host, which makes
        ``databricks auth token --host`` fail ("Use --profile to specify
        which profile") → empty token → a silent ``status=401``. Selecting
        by ``--profile`` avoids that.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ),
        ):
            executor = ClaudeSDKExecutor(gateway=True, databricks_profile="oss")
        helper = executor._extra_env["OMNIGENT_CLAUDE_API_KEY_HELPER"]
        # Proves the selector is --profile, not --host. A regression to --host
        # makes a two-profiles-one-host workspace yield an empty token → 401.
        self.assertIn('databricks auth token --profile "oss"', helper)
        # Scope to the CLI mint: it selects by --profile. The sdk fallback
        # separately passes --host for its own workspace guard (identity is
        # still pinned by --profile), so assert on the mint, not the whole helper.
        self.assertNotIn("databricks auth token --host", helper)
        # `--force-refresh` only exists in Databricks CLI >= v0.296.0, so it
        # stays behind a `--help` capability probe — an older CLI rejects the
        # unknown flag and yields an empty token → silent 401.
        self.assertIn("databricks auth token --help", helper)
        # And even where it exists it is only ATTEMPTED: it fails outright on a
        # stale refresh token, so an empty result must fall back to the cached
        # token rather than turning a usable credential into an auth failure.
        self.assertIn("--force-refresh", helper)
        self.assertIn('if [ -z "$token" ]; then', helper)

    def test_databricks_flag_no_creds_raises(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.claude_sdk_executor._resolve_gateway_env", return_value={}),
        ):
            with self.assertRaises(EnvironmentError):
                ClaudeSDKExecutor(gateway=True)

    def test_databricks_flag_with_host_override(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.databricks_executor._read_databrickscfg") as read_cfg,
        ):
            executor = ClaudeSDKExecutor(
                gateway=True,
                databricks_profile="missing-profile",
                gateway_host="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/anthropic",
                gateway_auth_command="printf token",
            )

        read_cfg.assert_not_called()
        self.assertEqual(
            executor._extra_env["ANTHROPIC_BASE_URL"],
            "https://example.databricks.com/ai-gateway/anthropic",
        )
        self.assertEqual(
            executor._extra_env["OMNIGENT_CLAUDE_API_KEY_HELPER"],
            "printf token",
        )
        self.assertEqual(executor._extra_env["ENABLE_TOOL_SEARCH"], "true")

    def test_databricks_flag_with_host_override_requires_base_url(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        with (
            patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(OSError, "GATEWAY_BASE_URL"),
        ):
            ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://example.databricks.com/",
                gateway_auth_command="printf token",
            )

    def test_databricks_flag_with_host_override_requires_auth_command(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        with (
            patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(OSError, "GATEWAY_AUTH_COMMAND"),
        ):
            ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/anthropic",
            )

    def test_databricks_false_no_extra_env(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.spec.types import RetryPolicy

        with patch.dict("os.environ"):
            os.environ.pop("OMNIGENT_CLAUDE_CODE_ENTRYPOINT", None)
            executor = ClaudeSDKExecutor(gateway=False)
        # gateway=False → no Databricks env, but Tool Search and RetryPolicy
        # CLI env are always merged in.
        self.assertEqual(
            executor._extra_env,
            {
                "ENABLE_TOOL_SEARCH": "true",
                **RetryPolicy().claude_cli.env(),
            },
        )

    def test_databricks_profile_default_model_used_when_unset(self):
        """gateway=True (profile-derived) + no model → Databricks default.

        On the Databricks-profile gateway path (transport derived from
        ~/.databrickscfg, no gateway base URL supplied directly), a missing
        model falls back to the Databricks default. The neutral
        generic-provider gateway path never does this (see
        ``test_neutral_gateway_no_model_does_not_inject_databricks_default``).

        Live model discovery is stubbed unavailable here so the resolver drops
        to the bundled catalog — its documented last resort; the discovery-first
        path is covered by ``test_databricks_profile_uses_discovered_model``.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t():
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True)

            captured: dict[str, str | None] = {}
            event_loop_thread = threading.get_ident()

            def _resolve_model(provider_name: str, *, family: str) -> SimpleNamespace:
                self.assertNotEqual(threading.get_ident(), event_loop_thread)
                self.assertEqual((provider_name, family), ("databricks", "claude"))
                return SimpleNamespace(model_id="catalog-databricks-claude-default")

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["model"] = model
                raise RuntimeError("stop after model resolution")

            with (
                patch(
                    "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
                    side_effect=RuntimeError("live listing unavailable"),
                ),
                patch(
                    "omnigent.models.model_catalog.resolve_catalog_model",
                    side_effect=_resolve_model,
                ),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertEqual(captured["model"], "catalog-databricks-claude-default")

        _run(_t())

    def test_databricks_profile_uses_discovered_model(self):
        """gateway=True (profile-derived) + no model → the workspace's live model.

        The resolver prefers the live Unity Catalog listing over the bundled
        catalog, walking the ``opus > sonnet > haiku > fable`` precedence
        claude-native falls back to; the bundled ``databricks-*`` catalog is
        only the last resort (see ``..._default_model_used_when_unset``).
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t():
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True)

            captured: dict[str, str | None] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["model"] = model
                raise RuntimeError("stop after model resolution")

            with (
                patch(
                    "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
                    return_value=SimpleNamespace(
                        host="https://example.cloud.databricks.com", token="dapi_test_token"
                    ),
                ),
                patch(
                    "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
                    return_value=SimpleNamespace(
                        families={
                            "sonnet": "system.ai.claude-sonnet-5",
                            "opus": "system.ai.claude-opus-5",
                        }
                    ),
                ),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            # opus outranks sonnet in the family precedence.
            self.assertEqual(captured["model"], "system.ai.claude-opus-5")

        _run(_t())

    def test_databricks_profile_model_resolution_cached_across_turns(self):
        """The unpinned-session catalog resolution runs once per executor."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t():
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True)

            captured: list[str | None] = []
            resolve_calls: list[str | None] = []

            def fake_resolver(profile):
                resolve_calls.append(profile)
                return "system.ai.claude-opus-5"

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured.append(model)
                raise RuntimeError("stop after model resolution")

            with (
                patch(
                    "omnigent.inner.claude_sdk_executor._resolve_databricks_claude_model",
                    side_effect=fake_resolver,
                ),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        async for _ in executor.run_turn(
                            [{"role": "user", "content": "hi"}], [], ""
                        ):
                            pass

            self.assertEqual(captured, ["system.ai.claude-opus-5"] * 2)
            self.assertEqual(len(resolve_calls), 1)

        _run(_t())

    def test_databricks_profile_model_substitution_warns(self):
        """An unpinned session's silent model pick must emit a WARNING."""
        from omnigent.inner.claude_sdk_executor import _resolve_databricks_claude_model

        with (
            patch(
                "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
                return_value=SimpleNamespace(
                    host="https://example.cloud.databricks.com", token="dapi_test_token"
                ),
            ),
            patch(
                "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
                return_value=SimpleNamespace(
                    families={
                        "sonnet": "system.ai.claude-sonnet-5",
                        "opus": "system.ai.claude-opus-5",
                    }
                ),
            ),
            self.assertLogs("omnigent.inner.claude_sdk_executor", level="WARNING") as logs,
        ):
            resolved = _resolve_databricks_claude_model("repro")

        self.assertEqual(resolved, "system.ai.claude-opus-5")
        self.assertTrue(
            any("system.ai.claude-opus-5" in message for message in logs.output),
            f"no WARNING names the substituted model: {logs.output}",
        )

    def test_databricks_catalog_fallback_substitution_warns(self):
        """The bundled-catalog fallback is also a substitution; it must warn."""
        from omnigent.inner.claude_sdk_executor import _resolve_databricks_claude_model

        with (
            patch(
                "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
                side_effect=RuntimeError("live listing unavailable"),
            ),
            patch(
                "omnigent.models.model_catalog.resolve_catalog_model",
                return_value=SimpleNamespace(model_id="databricks-claude-default"),
            ),
            self.assertLogs("omnigent.inner.claude_sdk_executor", level="WARNING") as logs,
        ):
            resolved = _resolve_databricks_claude_model("repro")

        self.assertEqual(resolved, "databricks-claude-default")
        self.assertTrue(
            any(
                "databricks-claude-default" in message and "bundled catalog" in message
                for message in logs.output
            ),
            f"no WARNING names the catalog-fallback model: {logs.output}",
        )

    def test_neutral_gateway_no_model_does_not_inject_databricks_default(self):
        """Neutral gateway (base URL supplied directly) + no model → ``None``.

        The neutral generic-provider gateway transport never falls back to a
        ``databricks-*`` model: the Omnigent producer resolves a concrete model
        before spawning, so the executor passes ``None`` through to the SDK.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://gateway.example.com",
                base_url_override="https://gateway.example.com/v1",
                gateway_auth_command="printf token",
            )

            captured: dict[str, str | None] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["model"] = model
                raise RuntimeError("stop after model resolution")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertIsNone(captured["model"])

        _run(_t())

    def test_gateway_pins_family_aliases_to_served_ids(self):
        """A gateway turn pins every family alias to an id the gateway serves.

        Claude Code's refusal-fallback resolves the ``opus`` alias through
        ``ANTHROPIC_DEFAULT_OPUS_MODEL``; unpinned it lands on a canonical
        vendor id a gateway serving its own ids rejects (``model_not_found``).
        The executor lists the gateway's models and pins each alias to a
        served id. See ``_apply_gateway_model_vocabulary``.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.models.model_catalog import ModelEntry, ModelListing

        async def _t():
            executor = ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://gateway.example.com",
                base_url_override="https://gateway.example.com/anthropic",
                gateway_auth_command="printf token",
                model="gw-claude-fable-5",
            )

            captured: dict[str, dict[str, str]] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["env"] = dict(options.env or {})
                captured["settings"] = json.loads(options.settings or "{}")
                raise RuntimeError("stop after env assembly")

            listing = ModelListing(
                source="openai-compatible",
                verified=True,
                models=(
                    ModelEntry(id="gw-claude-fable-5", family="claude"),
                    ModelEntry(id="gw-claude-opus-4-7", family="claude"),
                    ModelEntry(id="gw-claude-opus-4-8", family="claude"),
                    # A newer Opus alongside 4.8 — the shape that broke the
                    # refusal-fallback: the alias must track the newest while
                    # the rewrites still cover the older generation the CLI's
                    # own route table can name.
                    ModelEntry(id="gw-claude-opus-5", family="claude"),
                    ModelEntry(id="gw-claude-sonnet-5", family="claude"),
                    ModelEntry(id="gw-claude-haiku-4-5", family="claude"),
                    ModelEntry(id="gw-gpt-5-6", family="openai"),
                ),
                note="",
            )
            with (
                patch("omnigent.models.model_catalog.listing_for_provider", return_value=listing),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            env = captured["env"]
            self.assertEqual(env["CLAUDE_AGENT_SDK_CLIENT_APP"], "omnigent")
            # Newest served generation per family; the non-Claude id is ignored.
            self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "gw-claude-opus-5")
            self.assertEqual(env["ANTHROPIC_DEFAULT_FABLE_MODEL"], "gw-claude-fable-5")
            self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "gw-claude-sonnet-5")
            self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "gw-claude-haiku-4-5")
            # Every served Claude generation is reachable by its canonical
            # spelling, so whichever id the CLI's route table names resolves —
            # including the 4.8 the newest-Opus alias no longer points at.
            self.assertEqual(
                captured["settings"]["modelOverrides"],
                {
                    "claude-fable-5": "gw-claude-fable-5",
                    "claude-opus-4-7": "gw-claude-opus-4-7",
                    "claude-opus-4-8": "gw-claude-opus-4-8",
                    "claude-opus-5": "gw-claude-opus-5",
                    "claude-sonnet-5": "gw-claude-sonnet-5",
                    "claude-haiku-4-5": "gw-claude-haiku-4-5",
                },
            )

        _run(_t())

    def test_gateway_listing_without_claude_models_pins_nothing(self):
        """A gateway that lists no Claude models leaves the aliases unpinned.

        The served ids are unknown, so the executor must not invent pins;
        an unpinned alias is today's behavior, not a regression.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.models.model_catalog import ModelEntry, ModelListing

        async def _t():
            executor = ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://gateway.example.com",
                base_url_override="https://gateway.example.com/v1",
                gateway_auth_command="printf token",
                model="gpt-5",
            )

            captured: dict[str, dict[str, str]] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["env"] = dict(options.env or {})
                raise RuntimeError("stop after env assembly")

            listing = ModelListing(
                source="openai-compatible",
                verified=True,
                models=(ModelEntry(id="gpt-5", family="openai"),),
                note="",
            )
            with (
                patch("omnigent.models.model_catalog.listing_for_provider", return_value=listing),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertFalse({k for k in captured["env"] if k.startswith("ANTHROPIC_DEFAULT_")})

        _run(_t())

    def test_claude_code_entrypoint_is_forwarded_when_set(self):
        """``OMNIGENT_CLAUDE_CODE_ENTRYPOINT`` is sent to the CLI as ``CLAUDE_CODE_ENTRYPOINT``."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        with patch.dict("os.environ", {"OMNIGENT_CLAUDE_CODE_ENTRYPOINT": "cli"}):
            executor = ClaudeSDKExecutor(model="claude-sonnet-4-5")
        self.assertEqual(executor._extra_env["CLAUDE_CODE_ENTRYPOINT"], "cli")

        with patch.dict("os.environ"):
            os.environ.pop("OMNIGENT_CLAUDE_CODE_ENTRYPOINT", None)
            executor = ClaudeSDKExecutor(model="claude-sonnet-4-5")
        self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", executor._extra_env)

    def test_explicit_family_pins_are_not_overwritten(self):
        """Pre-set ``ANTHROPIC_DEFAULT_*_MODEL`` pins win over the listing.

        A launch config that already pins every alias must be respected
        verbatim. The gateway is still listed, because pinning an alias says
        nothing about how this gateway spells the canonical ids Claude Code
        names on its own — those rewrites are needed either way.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.models.model_catalog import ModelEntry, ModelListing

        async def _t():
            executor = ClaudeSDKExecutor(
                gateway=True,
                gateway_host="https://gateway.example.com",
                base_url_override="https://gateway.example.com/anthropic",
                gateway_auth_command="printf token",
                model="gw-claude-fable-5",
            )
            executor._extra_env["ANTHROPIC_DEFAULT_FABLE_MODEL"] = "pinned-fable"
            executor._extra_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = "pinned-opus"
            executor._extra_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = "pinned-sonnet"
            executor._extra_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "pinned-haiku"

            captured: dict[str, dict[str, str]] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["env"] = dict(options.env or {})
                captured["settings"] = json.loads(options.settings or "{}")
                raise RuntimeError("stop after env assembly")

            listing = ModelListing(
                source="openai-compatible",
                verified=True,
                models=(ModelEntry(id="gw-claude-opus-4-8", family="claude"),),
                note="",
            )
            with (
                patch("omnigent.models.model_catalog.listing_for_provider", return_value=listing),
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            for alias in ("FABLE", "OPUS", "SONNET", "HAIKU"):
                self.assertEqual(
                    captured["env"][f"ANTHROPIC_DEFAULT_{alias}_MODEL"],
                    f"pinned-{alias.lower()}",
                )
            self.assertEqual(
                captured["settings"]["modelOverrides"],
                {"claude-opus-4-8": "gw-claude-opus-4-8"},
            )

        _run(_t())

    def test_gateway_model_passes_through(self):
        """Explicit model on the gateway path passes through unchanged."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t():
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True, model="databricks-claude-sonnet-4-6")

            captured: dict[str, str | None] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["model"] = model
                raise RuntimeError("stop after model resolution")

            with (
                patch(
                    "omnigent.models.model_catalog.subprocess.run",
                    side_effect=AssertionError("unexpected authentication subprocess"),
                ) as auth_subprocess,
                patch(
                    "omnigent.models.model_catalog.httpx.Client",
                    side_effect=AssertionError("unexpected model-listing HTTP client"),
                ) as http_client,
                patch.object(
                    executor,
                    "_get_or_create_client_state",
                    side_effect=fake_get_or_create_client,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertEqual(captured["model"], "databricks-claude-sonnet-4-6")
            auth_subprocess.assert_not_called()
            http_client.assert_not_called()

        _run(_t())

    def test_no_databricks_default_when_databricks_off(self):
        """gateway=False keeps prior behavior: None falls through to the SDK."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor(gateway=False)
            captured: dict[str, str | None] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["model"] = model
                raise RuntimeError("stop after model resolution")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertIsNone(captured["model"])

        _run(_t())

    def test_databricks_opus_pins_thinking_to_adaptive(self):
        """gateway=True + opus sets ``thinking={"type": "adaptive", "display": "summarized"}``."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t(model):
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True, model=model)

            captured: dict[str, object] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["thinking"] = getattr(options, "thinking", None)
                raise RuntimeError("stop after options built")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertEqual(captured["thinking"], {"type": "adaptive", "display": "summarized"})

        # Legacy serving-endpoint and Unity Catalog spellings of the same tier.
        for model in ("databricks-claude-opus-4-7", "system.ai.claude-opus-4-7"):
            with self.subTest(model=model):
                _run(_t(model))

    def test_databricks_fable_pins_thinking_to_adaptive(self):
        """gateway=True + fable sets ``thinking={"type": "adaptive", "display": "summarized"}``.

        Fable (claude-fable-5) shares Opus 4.7/4.8's adaptive-only thinking
        surface, so the Databricks gateway rejects the CLI's default
        thinking=enabled for it too. If this stays unset, a fable session
        through the gateway 400s on the first request.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t(model):
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True, model=model)

            captured: dict[str, object] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["thinking"] = getattr(options, "thinking", None)
                raise RuntimeError("stop after options built")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertEqual(captured["thinking"], {"type": "adaptive", "display": "summarized"})

        # Legacy serving-endpoint and Unity Catalog spellings of the same tier.
        for model in ("databricks-claude-fable-5", "system.ai.claude-fable-5"):
            with self.subTest(model=model):
                _run(_t(model))

    def test_databricks_sonnet_leaves_thinking_unset(self):
        """gateway=True + non-adaptive-tier model preserves CLI default thinking."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.databricks_executor import DatabricksCredentials

        async def _t():
            with patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.cloud.databricks.com",
                    token="dapi_test_token",
                ),
            ):
                executor = ClaudeSDKExecutor(gateway=True, model="databricks-claude-sonnet-4-6")

            captured: dict[str, object] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["thinking"] = getattr(options, "thinking", None)
                raise RuntimeError("stop after options built")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertIsNone(captured["thinking"])

        _run(_t())

    def test_no_databricks_leaves_thinking_unset(self):
        """gateway=False does not touch ``thinking``; preserves CLI default."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor(gateway=False, model="claude-opus-4-7")
            captured: dict[str, object] = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["thinking"] = getattr(options, "thinking", None)
                raise RuntimeError("stop after options built")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertIsNone(captured["thinking"])

        _run(_t())

    def test_force_close_client_uses_process_tree_termination(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _Transport:
            def __init__(self):
                self._process = SimpleNamespace(returncode=None, pid=12345, wait=AsyncMock())
                self._stdout_stream = object()
                self._stdin_stream = object()
                self._stderr_stream = object()
                self._stderr_task_group = None
                self._ready = True

        client = SimpleNamespace(_query=None, _transport=_Transport())

        async def _t():
            with patch(
                "omnigent.inner.claude_sdk_executor._terminate_process_tree"
            ) as terminate_tree:
                await ClaudeSDKExecutor._force_close_client(client)
            terminate_tree.assert_called_once()

        _run(_t())

    def test_force_close_client_handles_sdk_without_stderr_task_group(self):
        # Regression: claude-agent-sdk >=0.2.x renamed the stderr reader from an
        # anyio task group (`_stderr_task_group`) to a single `_stderr_task`
        # TaskHandle. A transport shaped like the current SDK (no
        # `_stderr_task_group` attribute at all) must not raise AttributeError
        # out of `_force_close_client` — that exception escaped the runner's
        # lifespan shutdown and crashed it on every session stop.
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        stderr_task = SimpleNamespace(cancel=Mock())

        class _Transport:
            def __init__(self):
                self._process = SimpleNamespace(returncode=None, pid=12345, wait=AsyncMock())
                self._stdout_stream = object()
                self._stdin_stream = object()
                self._stderr_stream = object()
                self._stderr_task = stderr_task  # current SDK shape
                self._ready = True

        transport = _Transport()
        client = SimpleNamespace(_query=None, _transport=transport)

        async def _t():
            with patch(
                "omnigent.inner.claude_sdk_executor._terminate_process_tree"
            ) as terminate_tree:
                await ClaudeSDKExecutor._force_close_client(client)
            terminate_tree.assert_called_once()

        _run(_t())

        # New-shape stderr task was cancelled, the missing legacy attribute was
        # never created, and the handle was cleared.
        stderr_task.cancel.assert_called_once()
        self.assertFalse(hasattr(transport, "_stderr_task_group"))
        self.assertIsNone(transport._stderr_task)

    def test_claude_internal_write_files_omits_missing_config(self):
        from omnigent.inner.claude_sdk_executor import _claude_internal_write_files

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_path = home / ".claude.json"
            self.assertFalse(config_path.exists())
            with patch("omnigent.inner.claude_sdk_executor.pathlib.Path.home", return_value=home):
                paths = _claude_internal_write_files()

            self.assertEqual(paths, [])
            self.assertFalse(config_path.exists())

    def test_claude_internal_write_files_includes_existing_config(self):
        from omnigent.inner.claude_sdk_executor import _claude_internal_write_files

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_path = home / ".claude.json"
            config_path.write_text("{}\n", encoding="utf-8")
            with patch("omnigent.inner.claude_sdk_executor.pathlib.Path.home", return_value=home):
                paths = _claude_internal_write_files()

            self.assertEqual(paths, [config_path])

    def test_claude_internal_write_files_includes_credentials_when_present(self):
        from omnigent.inner.claude_sdk_executor import _claude_internal_write_files

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_path = home / ".claude.json"
            config_path.write_text("{}\n", encoding="utf-8")
            credentials_path = home / ".claude" / ".credentials.json"
            credentials_path.parent.mkdir(parents=True, exist_ok=True)
            credentials_path.write_text("{}\n", encoding="utf-8")
            with patch("omnigent.inner.claude_sdk_executor.pathlib.Path.home", return_value=home):
                paths = _claude_internal_write_files()

            self.assertEqual(paths, [config_path, credentials_path])


# ---------------------------------------------------------------------------
# Tests: MCP tool building
# ---------------------------------------------------------------------------


class TestBuildMcpTools(unittest.TestCase):
    def test_builds_tools_from_schemas(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        async def mock_executor(name, args):
            return {"result": "ok"}

        schemas = [
            {
                "name": "calc",
                "description": "Calculate",
                "parameters": {
                    "type": "object",
                    "properties": {"expr": {"type": "string"}},
                },
            },
        ]
        tools = _build_mcp_tools(schemas, mock_executor)
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0].name, "calc")

    def test_empty_schemas(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        self.assertEqual(_build_mcp_tools([], None), [])

    def test_handler_calls_executor(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        calls = []

        async def mock_executor(name, args):
            calls.append((name, args))
            return {"result": 42}

        schemas = [
            {
                "name": "add",
                "description": "Add",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            }
        ]
        tools = _build_mcp_tools(schemas, mock_executor)
        result = _run(tools[0].handler({"a": 1}))
        self.assertEqual(calls, [("add", {"a": 1})])
        self.assertIn("content", result)
        parsed = json.loads(result["content"][0]["text"])
        self.assertEqual(parsed["result"], 42)
        self.assertNotIn("isError", result)

    def test_handler_keeps_unicode_readable_and_surrogates_transport_safe(self):
        # The handler's text is what the model reads. \uXXXX escapes make every
        # non-ASCII character six characters long and several times the tokens,
        # which pushes ordinary non-English tool output past the harness's size
        # limit for tool results.
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        async def mock_executor(name, args):
            return {"stdout": "Спикер 1: привет", "path": "recording-\udcff.txt"}

        schemas = [
            {
                "name": "sh",
                "description": "Shell",
                "parameters": {"type": "object", "properties": {}},
            }
        ]
        tools = _build_mcp_tools(schemas, mock_executor)
        result = _run(tools[0].handler({}))
        text = result["content"][0]["text"]
        self.assertIn("Спикер 1: привет", text)
        self.assertNotIn("\\u0421", text)
        self.assertIn("\\udcff", text)
        text.encode("utf-8")
        self.assertEqual(
            json.loads(text),
            {"stdout": "Спикер 1: привет", "path": "recording-\udcff.txt"},
        )

    def test_handler_error_keeps_unicode_readable_and_surrogates_transport_safe(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        async def mock_executor(name, args):
            raise RuntimeError("ошибка для recording-\udcff.txt")

        schemas = [
            {
                "name": "sh",
                "description": "Shell",
                "parameters": {"type": "object", "properties": {}},
            }
        ]

        result = _run(_build_mcp_tools(schemas, mock_executor)[0].handler({}))

        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("ошибка", text)
        self.assertIn("\\udcff", text)
        text.encode("utf-8")
        self.assertEqual(json.loads(text), {"error": "ошибка для recording-\udcff.txt"})

    def test_handler_marks_blocked_result_as_error(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        async def mock_executor(name, args):
            return {"blocked": True, "reason": "Exceeded max tool calls"}

        schemas = [
            {
                "name": "add",
                "description": "Add",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            }
        ]
        tools = _build_mcp_tools(schemas, mock_executor)
        result = _run(tools[0].handler({"a": 1}))
        self.assertTrue(result["isError"])
        parsed = json.loads(result["content"][0]["text"])
        self.assertTrue(parsed["blocked"])

    def test_handler_marks_error_result_as_error(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        async def mock_executor(name, args):
            return {"error": "boom"}

        schemas = [
            {
                "name": "add",
                "description": "Add",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            }
        ]
        tools = _build_mcp_tools(schemas, mock_executor)
        result = _run(tools[0].handler({"a": 1}))
        self.assertTrue(result["isError"])
        parsed = json.loads(result["content"][0]["text"])
        self.assertEqual(parsed["error"], "boom")

    def test_handler_no_executor(self):
        from omnigent.inner.claude_sdk_executor import _build_mcp_tools

        schemas = [
            {
                "name": "x",
                "description": "x",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            }
        ]
        tools = _build_mcp_tools(schemas, None)
        result = _run(tools[0].handler({}))
        parsed = json.loads(result["content"][0]["text"])
        self.assertIn("error", parsed)


# ---------------------------------------------------------------------------
# Tests: Databricks env resolution
# ---------------------------------------------------------------------------


class TestResolveGatewayEnv(unittest.TestCase):
    def test_from_profile(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://example.databricks.com",
                    token="dapi_abc123",
                ),
            ),
        ):
            env = _resolve_gateway_env()
            self.assertEqual(
                env["ANTHROPIC_BASE_URL"],
                "https://example.databricks.com/ai-gateway/anthropic",
            )
            self.assertEqual(env["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"], "900000")
            self.assertIn(
                'databricks auth token --host "https://example.databricks.com"',
                env["OMNIGENT_CLAUDE_API_KEY_HELPER"],
            )
            self.assertEqual(
                env["ANTHROPIC_CUSTOM_HEADERS"],
                "x-databricks-use-coding-agent-mode: true",
            )
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)

    def test_databricks_gateway_negotiates_betas(self):
        """A real Databricks Unity Gateway base URL negotiates betas, not disables them.

        Blanket-disabling betas makes Claude Code strip ``interleaved-thinking``,
        which the Databricks gateway then rejects with a thinking-block 400. On a
        genuine gateway we set ``CLAUDE_CODE_USE_GATEWAY`` and leave the disable
        flag off (matching claude-native), switching off only the advisor tool the
        gateway rejects.
        """
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(
                    host="https://wkspc.cloud.databricks.com",
                    token="dapi_abc123",
                ),
            ),
        ):
            env = _resolve_gateway_env()
        self.assertEqual(env["CLAUDE_CODE_USE_GATEWAY"], "1")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"], "1")
        self.assertNotIn("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", env)
        self.assertEqual(
            env["ANTHROPIC_CUSTOM_HEADERS"].splitlines(),
            [
                "x-databricks-use-coding-agent-mode: true",
                "Databricks-Custom-Coding-Agent: claude-code",
                "Databricks-Custom-Client-Surfaces: omnigent",
            ],
        )

    def test_non_databricks_gateway_keeps_beta_disable(self):
        """A gateway host outside the trusted Databricks domains keeps the workaround.

        A generic gateway (or a mock server) can't negotiate betas, so the
        original ``CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`` behavior is preserved.
        """
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                # Not under a trusted Databricks parent domain.
                return_value=DatabricksCredentials(
                    host="https://example.databricks.com", token="t"
                ),
            ),
        ):
            env = _resolve_gateway_env()
        self.assertEqual(env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"], "1")
        self.assertNotIn("CLAUDE_CODE_USE_GATEWAY", env)
        self.assertNotIn("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", env)

    def test_strips_trailing_slash(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env
        from omnigent.inner.databricks_executor import DatabricksCredentials

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg",
                return_value=DatabricksCredentials(host="https://my-workspace.com/", token="tok"),
            ),
        ):
            env = _resolve_gateway_env()
            self.assertFalse(env["ANTHROPIC_BASE_URL"].endswith("//"))
            self.assertTrue(env["ANTHROPIC_BASE_URL"].endswith("/ai-gateway/anthropic"))

    def test_no_creds_returns_empty(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.databricks_executor._read_databrickscfg", return_value=None),
            # Host derivation no longer needs a static token, so "no creds"
            # must also mean no host is resolvable from ~/.databrickscfg.
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg_host",
                return_value=None,
            ),
        ):
            env = _resolve_gateway_env()
            self.assertEqual(env, {})

    def test_oauth_profile_without_token_resolves_from_host(self):
        """An OAuth U2M profile (host, no static token) must resolve.

        The SDK resolver returns ``None`` when it cannot mint a bearer
        (e.g. no Databricks CLI OAuth state on this machine), but the
        profile's ``host`` is always present — and the generated auth
        command mints the bearer at request time — so the gateway env
        must still resolve instead of failing with "requires gateway
        credentials".
        """
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.databricks_executor._read_databrickscfg", return_value=None),
            patch(
                "omnigent.inner.databricks_executor._read_databrickscfg_host",
                return_value="https://adb-12345.azuredatabricks.net",
            ),
        ):
            env = _resolve_gateway_env("my-oauth-profile")
        self.assertEqual(
            env["ANTHROPIC_BASE_URL"],
            "https://adb-12345.azuredatabricks.net/ai-gateway/anthropic",
        )
        self.assertIn(
            'databricks auth token --profile "my-oauth-profile"',
            env["OMNIGENT_CLAUDE_API_KEY_HELPER"],
        )

    def test_host_override_skips_profile_lookup(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        with patch("omnigent.inner.databricks_executor._read_databrickscfg") as read_cfg:
            env = _resolve_gateway_env(
                profile="missing-profile",
                host_override="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/anthropic",
                auth_command_override="printf token",
            )

        read_cfg.assert_not_called()
        self.assertEqual(
            env["ANTHROPIC_BASE_URL"],
            "https://example.databricks.com/ai-gateway/anthropic",
        )
        self.assertEqual(env["OMNIGENT_CLAUDE_API_KEY_HELPER"], "printf token")
        self.assertEqual(
            env["ANTHROPIC_CUSTOM_HEADERS"],
            "x-databricks-use-coding-agent-mode: true",
        )

    def test_generic_provider_gateway_omits_databricks_header(self):
        """Non-Databricks gateways must not receive the Databricks mode header."""
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        env = _resolve_gateway_env(
            base_url_override="https://mock-llm.example/v1",
            auth_command_override="printf sk-test",
        )
        self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", env)

    def test_generic_provider_on_unity_gateway_gets_attribution(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        # The worker's own custom headers belong to whatever launched it, not the gateway.
        ambient = {"ANTHROPIC_CUSTOM_HEADERS": "X-Trace: drop", "OMNIGENT_CLIENT_SURFACE": "web"}
        with patch.dict("os.environ", ambient, clear=True):
            env = _resolve_gateway_env(
                base_url_override="https://wkspc.cloud.databricks.com/ai-gateway/anthropic",
                auth_command_override="printf sk-test",
            )
        self.assertEqual(env["CLAUDE_CODE_USE_GATEWAY"], "1")
        self.assertNotIn("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", env)
        self.assertEqual(
            env["ANTHROPIC_CUSTOM_HEADERS"].splitlines(),
            [
                "Databricks-Custom-Coding-Agent: claude-code",
                "Databricks-Custom-Client-Surfaces: omnigent-web",
            ],
        )
        self.assertEqual(env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"], "1")

    def test_host_override_requires_base_url(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        with self.assertRaisesRegex(OSError, "GATEWAY_BASE_URL"):
            _resolve_gateway_env(
                host_override="https://example.databricks.com/",
                auth_command_override="printf token",
            )

    def test_host_override_requires_auth_command(self):
        from omnigent.inner.claude_sdk_executor import _resolve_gateway_env

        with self.assertRaisesRegex(OSError, "GATEWAY_AUTH_COMMAND"):
            _resolve_gateway_env(
                host_override="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/anthropic",
            )


# ---------------------------------------------------------------------------
# Tests: Gateway model vocabulary (alias pins + canonical rewrites)
# ---------------------------------------------------------------------------


class TestGatewayModelVocabulary(unittest.TestCase):
    def test_brokered_credential_failure_does_not_abort_or_cache_discovery(self):
        from omnigent.inner.claude_sdk_executor import (
            ClaudeSDKExecutor,
            _GatewayModelVocabulary,
        )

        credential = Mock(side_effect=[RuntimeError("secret credential detail"), "fresh-token"])
        executor = ClaudeSDKExecutor.__new__(ClaudeSDKExecutor)
        executor._prepared_cli = SimpleNamespace(
            model_access=SimpleNamespace(credential=credential)
        )
        executor._gateway = True
        executor._gateway_vocabulary = None
        env = {"ANTHROPIC_BASE_URL": "https://gw.example.com/anthropic"}
        vocabulary = _GatewayModelVocabulary(
            alias_pins={"ANTHROPIC_DEFAULT_OPUS_MODEL": "gw-opus"},
            model_overrides={"claude-opus-4-8": "gw-opus"},
        )

        with (
            patch(
                "omnigent.inner.claude_sdk_executor._gateway_model_vocabulary",
                return_value=vocabulary,
            ) as listing,
            patch("omnigent.inner.claude_sdk_executor.logger.warning") as warning,
        ):
            self.assertEqual(_run(executor._apply_gateway_model_vocabulary(env, None)), {})
            self.assertIsNone(executor._gateway_vocabulary)
            listing.assert_not_called()
            self.assertNotIn("secret credential detail", str(warning.call_args_list))

            self.assertEqual(
                _run(executor._apply_gateway_model_vocabulary(env, None)),
                {"claude-opus-4-8": "gw-opus"},
            )
            self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "gw-opus")
            listing.assert_called_once_with(
                "https://gw.example.com/anthropic", None, api_key="fresh-token"
            )
            self.assertIs(executor._gateway_vocabulary, vocabulary)
            self.assertEqual(credential.call_count, 2)

    def test_pins_map_served_families_to_env_vars(self):
        from omnigent.inner.claude_sdk_executor import _gateway_model_vocabulary
        from omnigent.models.model_catalog import ModelEntry, ModelListing

        listing = ModelListing(
            source="openai-compatible",
            verified=True,
            models=(
                ModelEntry(id="databricks-claude-opus-4-8", family="claude"),
                ModelEntry(id="databricks-claude-fable-5", family="claude"),
                ModelEntry(id="databricks-gpt-5-6", family="openai"),
            ),
            note="",
        )
        for api_key in (None, "dummy-listing-key"):
            with self.subTest(api_key=api_key):
                with patch(
                    "omnigent.models.model_catalog.listing_for_provider", return_value=listing
                ) as lister:
                    vocabulary = _gateway_model_vocabulary(
                        "https://gw.example.com/anthropic", "printf tok", api_key
                    )
                self.assertEqual(
                    vocabulary.alias_pins,
                    {
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
                        "ANTHROPIC_DEFAULT_FABLE_MODEL": "databricks-claude-fable-5",
                    },
                )
                # Same listing, second half of the vocabulary: the canonical spelling
                # Claude Code names itself, rewritten to what this gateway serves. The
                # non-Claude id contributes to neither half.
                self.assertEqual(
                    vocabulary.model_overrides,
                    {
                        "claude-opus-4-8": "databricks-claude-opus-4-8",
                        "claude-fable-5": "databricks-claude-fable-5",
                    },
                )
                # The listing is fetched as a gateway transport: the base URL and the
                # static key or dynamic command, not a Databricks profile.
                provider = lister.call_args.args[0]
                self.assertEqual(provider.base_url, "https://gw.example.com/anthropic")
                self.assertEqual(provider.auth_command, None if api_key else "printf tok")
                self.assertEqual(provider.api_key, api_key)
                self.assertIsNone(provider.profile)

    def test_nothing_when_the_listing_has_no_claude_models(self):
        from omnigent.inner.claude_sdk_executor import (
            _EMPTY_GATEWAY_VOCABULARY,
            _gateway_model_vocabulary,
        )
        from omnigent.models.model_catalog import ModelListing

        listing = ModelListing(source="openai-compatible", verified=True, models=(), note="")
        with patch("omnigent.models.model_catalog.listing_for_provider", return_value=listing):
            self.assertEqual(
                _gateway_model_vocabulary("https://gw.example.com/anthropic", "printf tok"),
                _EMPTY_GATEWAY_VOCABULARY,
            )

    def test_nothing_when_the_listing_fails(self):
        """A failed listing is swallowed — today's behavior is the safe default."""
        from omnigent.inner.claude_sdk_executor import (
            _EMPTY_GATEWAY_VOCABULARY,
            _gateway_model_vocabulary,
        )

        with patch(
            "omnigent.models.model_catalog.listing_for_provider",
            side_effect=RuntimeError("listing unavailable"),
        ):
            self.assertEqual(
                _gateway_model_vocabulary("https://gw.example.com/anthropic", "printf tok"),
                _EMPTY_GATEWAY_VOCABULARY,
            )

    def test_direct_endpoint_never_lists_or_pins(self):
        """Off the gateway transport the CLI resolves canonical ids itself."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        executor = ClaudeSDKExecutor()
        env = {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}
        listing = Mock()
        with patch("omnigent.models.model_catalog.listing_for_provider", listing):
            overrides = _run(executor._apply_gateway_model_vocabulary(env, None))
        self.assertEqual(env, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"})
        self.assertEqual(overrides, {})
        listing.assert_not_called()

    def test_preset_pins_are_respected_but_rewrites_still_apply(self):
        """A launch config that pins aliases still needs the id rewrites.

        Pinning ``opus`` tells Claude Code which model the *alias* means. It
        says nothing about how this gateway spells the canonical ids the CLI
        names on its own, so the rewrites must be derived either way.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.models.model_catalog import ModelEntry, ModelListing

        listing = ModelListing(
            source="openai-compatible",
            verified=True,
            models=(ModelEntry(id="gw-claude-opus-4-8", family="claude"),),
            note="",
        )
        executor = ClaudeSDKExecutor.__new__(ClaudeSDKExecutor)
        executor._prepared_cli = None
        executor._gateway = True
        executor._gateway_vocabulary = None
        env = {
            "ANTHROPIC_BASE_URL": "https://gw.example.com/anthropic",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "gw-claude-opus-5",
        }
        with patch("omnigent.models.model_catalog.listing_for_provider", return_value=listing):
            overrides = _run(executor._apply_gateway_model_vocabulary(env, "printf tok"))
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "gw-claude-opus-5")
        self.assertEqual(overrides, {"claude-opus-4-8": "gw-claude-opus-4-8"})

    def test_settings_payload_carries_helper_and_rewrites(self):
        from omnigent.inner.claude_sdk_executor import _claude_settings_payload

        self.assertEqual(
            json.loads(_claude_settings_payload(None, {})), {"autoCompactEnabled": True}
        )
        self.assertEqual(
            json.loads(_claude_settings_payload("printf tok", {"claude-opus-4-8": "gw-opus"})),
            {
                "autoCompactEnabled": True,
                "apiKeyHelper": "printf tok",
                "modelOverrides": {"claude-opus-4-8": "gw-opus"},
            },
        )
        # No credential helper, but a gateway that still needs the rewrites.
        self.assertEqual(
            json.loads(_claude_settings_payload(None, {"claude-opus-4-8": "gw-opus"})),
            {"autoCompactEnabled": True, "modelOverrides": {"claude-opus-4-8": "gw-opus"}},
        )
        # The connector opt-out rides alongside gateway settings, or alone.
        self.assertEqual(
            json.loads(
                _claude_settings_payload(
                    "printf tok",
                    {"claude-opus-4-8": "gw-opus"},
                    disable_claude_ai_connectors=True,
                )
            ),
            {
                "autoCompactEnabled": True,
                "apiKeyHelper": "printf tok",
                "modelOverrides": {"claude-opus-4-8": "gw-opus"},
                "disableClaudeAiConnectors": True,
            },
        )
        self.assertEqual(
            json.loads(_claude_settings_payload(None, {}, disable_claude_ai_connectors=True)),
            {"autoCompactEnabled": True, "disableClaudeAiConnectors": True},
        )


# ---------------------------------------------------------------------------
# Tests: Empty prompt handling
# ---------------------------------------------------------------------------


class TestEmptyPrompt(unittest.TestCase):
    def test_empty_prompt_yields_turn_complete(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor()
            events = [e async for e in executor.run_turn([], [], "")]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            # Empty-prompt short-circuit signals "no assistant text this
            # turn" via ``response=None`` rather than an empty string.
            self.assertIsNone(events[0].response)

        _run(_t())


class TestSystemMessages(unittest.TestCase):
    def test_databricks_auth_uses_api_key_helper_settings(self):
        for windows_static in (False, True):
            with self.subTest(windows_static=windows_static):
                self._assert_api_key_helper_settings(windows_static)

    def _assert_api_key_helper_settings(self, windows_static):
        import shlex

        from omnigent.inner import claude_sdk_executor as ex
        from omnigent.models.model_catalog import ModelListing

        ClaudeSDKExecutor = ex.ClaudeSDKExecutor
        token = "dummy-static-'quoted-key"
        command = (
            f"printf %s {shlex.quote(token)}"
            if windows_static
            else "databricks auth token --host https://host"
        )
        listing = ModelListing(source="openai-compatible", verified=True, models=(), note="")
        discovered = []
        captured_options = []
        transport_env = {
            "HARNESS_CLAUDE_SDK_API_KEY_HELPER": command,
            "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND": command,
        }
        connect_env = {}

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types()):
            ResultMessage = _ResultMessage

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    super().__init__(options)
                    captured_options.append(options)

                async def connect(self):
                    child_env = {**os.environ, **self.options.env}
                    connect_env.update(
                        (name, child_env[name]) for name in transport_env if name in child_env
                    )

                async def receive_response(self):
                    yield _ResultMessage("default", "ok")

        def _resolve_gateway_env(
            profile=None,
            *,
            host_override=None,
            base_url_override=None,
            auth_command_override=None,
            auth_refresh_interval_ms=None,
        ):
            return {
                "ANTHROPIC_BASE_URL": base_url_override or "https://host/ai-gateway/anthropic",
                "OMNIGENT_CLAUDE_API_KEY_HELPER": command,
                "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
                "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
            }

        shim_upstream: dict[str, str] = {}

        async def _t():
            with (
                patch.dict(os.environ, transport_env),
                patch(
                    "omnigent.inner.claude_sdk_executor._resolve_gateway_env",
                    _resolve_gateway_env,
                ),
                patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK),
                patch.object(ex, "IS_WINDOWS", windows_static),
                patch.object(
                    ex.model_catalog, "listing_for_provider", return_value=listing
                ) as lister,
                patch.object(
                    ex, "PrivateStaticKeyFile", wraps=ex.PrivateStaticKeyFile
                ) as create_key,
            ):
                executor = ClaudeSDKExecutor(
                    gateway=True,
                    gateway_host="https://host",
                    base_url_override="https://host/ai-gateway/anthropic",
                    gateway_auth_command="printf token",
                )
                credential_file = None
                try:
                    for _turn in range(2):
                        events = [
                            e
                            async for e in executor.run_turn(
                                [{"role": "user", "content": "hello"}],
                                [],
                                "",
                            )
                        ]
                        self.assertEqual(len(events), 1)
                        state = executor._clients["default"]
                        if windows_static:
                            helper = json.loads(captured_options[0].settings)["apiKeyHelper"]
                            operand = helper.rsplit(" ", 1)[1]
                            path = Path(base64.b64decode(operand, validate=True).decode("utf-8"))
                            self.assertEqual(path.read_bytes(), token.encode("utf-8"))
                            self.assertEqual(state.static_key_file.path, path)
                            if credential_file is not None:
                                self.assertEqual(path, credential_file)
                            credential_file = path
                        else:
                            self.assertIsNone(state.static_key_file)
                    self.assertEqual(create_key.call_count, int(windows_static))
                    lister.assert_called_once()
                    discovered.append(lister.call_args.args[0])
                    self.assertIsNotNone(executor._gateway_shim)
                    shim_upstream["base_url"] = executor._gateway_shim.base_url
                    shim_upstream["upstream"] = executor._gateway_shim._upstream_base_url
                finally:
                    await executor.close()
                if credential_file is not None:
                    self.assertFalse(credential_file.parent.exists())

        _run(_t())

        self.assertEqual(len(captured_options), 1)
        settings = json.loads(captured_options[0].settings)
        if windows_static:
            self.assertNotIn(token, captured_options[0].settings)
            self.assertNotIn(
                base64.b64encode(token.encode()).decode(), captured_options[0].settings
            )
            self.assertNotIn(token, captured_options[0].env.values())
            self.assertEqual(connect_env, {})
            self.assertNotIn("dummy-static", captured_options[0].settings)
            self.assertEqual(discovered[0].api_key, token)
            self.assertIsNone(discovered[0].auth_command)
        else:
            self.assertEqual(settings["apiKeyHelper"], command)
            self.assertEqual(connect_env, transport_env)
            self.assertEqual(discovered[0].auth_command, command)
            self.assertIsNone(discovered[0].api_key)
        # The CLI talks to the loopback shim; the shim forwards to the
        # real gateway. A direct gateway URL here would mean the shim was
        # bypassed and opus thinking.display stays stripped.
        self.assertEqual(
            captured_options[0].env["ANTHROPIC_BASE_URL"],
            shim_upstream["base_url"],
        )
        self.assertTrue(shim_upstream["base_url"].startswith("http://127.0.0.1:"))
        self.assertEqual(shim_upstream["upstream"], "https://host/ai-gateway/anthropic")
        self.assertEqual(captured_options[0].env["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"], "900000")
        self.assertEqual(captured_options[0].env["ENABLE_TOOL_SEARCH"], "true")
        self.assertNotIn("OMNIGENT_CLAUDE_API_KEY_HELPER", captured_options[0].env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", captured_options[0].env)

    def test_auth_retry_surfaces_executor_error(self):
        from claude_agent_sdk.types import (
            ClaudeAgentOptions as SDKClaudeAgentOptions,
        )
        from claude_agent_sdk.types import (
            StreamEvent as SDKStreamEvent,
        )
        from claude_agent_sdk.types import (
            SystemMessage as SDKSystemMessage,
        )

        from omnigent.inner.claude_sdk_executor import CLAUDE_AUTH_FAILED_CODE, ClaudeSDKExecutor

        class _Sentinel:
            pass

        class _FakeSDK(_sdk_types()):
            AssistantMessage = _Sentinel
            ResultMessage = _Sentinel
            UserMessage = _Sentinel
            SystemMessage = SDKSystemMessage
            StreamEvent = SDKStreamEvent
            ClaudeAgentOptions = SDKClaudeAgentOptions
            messages: list[object] = []

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t(error_status: int | None, retry_error: str):
            _FakeSDK.messages = [
                SDKSystemMessage(
                    subtype="api_retry",
                    data={
                        "type": "system",
                        "subtype": "api_retry",
                        "attempt": 1,
                        "max_retries": 10,
                        "retry_delay_ms": 500,
                        "error_status": error_status,
                        "error": retry_error,
                    },
                )
            ]
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hello"}],
                        [],
                        "",
                    )
                ]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("authentication failed", events[0].message)
            self.assertIn(f"{retry_error}, status={error_status}", events[0].message)
            self.assertEqual(events[0].code, CLAUDE_AUTH_FAILED_CODE)
            # Non-gateway executor should point at the Claude Code login, not databrickscfg
            remediation = events[0].remediation or ""
            self.assertIn("claude auth login", remediation)
            self.assertNotIn("databrickscfg", remediation)
            self.assertIn(remediation, events[0].message)

        # Status alone (neutral error name) and error name alone each classify.
        for error_status, retry_error in (
            (401, "api_error"),
            (403, "api_error"),
            (None, "authentication_failed"),
        ):
            with self.subTest(error_status=error_status, retry_error=retry_error):
                _run(_t(error_status, retry_error))

    def test_auth_retry_databricks_gateway_mentions_databrickscfg(self):
        """Databricks-profile gateway auth errors should mention ~/.databrickscfg."""
        from claude_agent_sdk.types import (
            ClaudeAgentOptions as SDKClaudeAgentOptions,
        )
        from claude_agent_sdk.types import (
            StreamEvent as SDKStreamEvent,
        )
        from claude_agent_sdk.types import (
            SystemMessage as SDKSystemMessage,
        )

        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _Sentinel:
            pass

        class _FakeSDK(_sdk_types()):
            AssistantMessage = _Sentinel
            ResultMessage = _Sentinel
            UserMessage = _Sentinel
            SystemMessage = SDKSystemMessage
            StreamEvent = SDKStreamEvent
            ClaudeAgentOptions = SDKClaudeAgentOptions
            messages = [
                SDKSystemMessage(
                    subtype="api_retry",
                    data={
                        "type": "system",
                        "subtype": "api_retry",
                        "attempt": 1,
                        "max_retries": 10,
                        "retry_delay_ms": 500,
                        "error_status": 401,
                        "error": "authentication_failed",
                    },
                )
            ]

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            # Create a gateway executor that uses a Databricks profile path.
            # gateway=True + no host/base_url overrides → _gateway_uses_databricks_profile is True.
            # Patch _resolve_gateway_env to avoid needing a real ~/.databrickscfg.
            with patch(
                "omnigent.inner.claude_sdk_executor._resolve_gateway_env",
                return_value={
                    "ANTHROPIC_BASE_URL": "https://host/ai-gateway/anthropic",
                    "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
                    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
                    "OMNIGENT_CLAUDE_API_KEY_HELPER": "databricks auth token ...",
                },
            ):
                executor = ClaudeSDKExecutor(gateway=True)
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hello"}],
                        [],
                        "",
                    )
                ]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("authentication failed", events[0].message)
            # Databricks gateway should mention databrickscfg
            self.assertIn("databrickscfg", events[0].remediation or "")

        _run(_t())


# ---------------------------------------------------------------------------
# Tests: skills_filter → SDK skills option translation + plugin manifest
# ---------------------------------------------------------------------------


class TestSkillsFilterTranslation(unittest.TestCase):
    """
    Pin the mapping from the spec's ``skills_filter`` to the
    Claude Agent SDK's ``skills`` option.

    The filter has three meaningful values; getting any of them
    wrong silently changes which user / project / bundled skills
    the model sees. This is the seam between AGENTSPEC.md's YAML
    ``skills:`` field and the SDK's documented ``skills`` knob.
    """

    def test_all_lets_sdk_default_setting_sources(self) -> None:
        """
        ``"all"`` → SDK ``skills="all"`` and
        ``setting_sources=None`` (the SDK's default-derivation
        kicks in, producing ``["user", "project"]``).

        Claim: setting_sources is ``None`` (not ``[]``), letting
        the SDK fill it in. A regression that hardcoded an
        explicit list here would freeze the default and miss
        future SDK changes.
        """
        from omnigent.inner.claude_sdk_executor import _resolve_skills_option

        result = _resolve_skills_option("all")
        assert result is not None
        self.assertEqual(result.skills, "all")
        self.assertIsNone(result.setting_sources)

    def test_none_zeros_skills_and_setting_sources(self) -> None:
        """
        ``"none"`` → SDK ``skills=[]`` AND
        ``setting_sources=[]``.

        BOTH must be set to truly suppress host skills. The SDK's
        ``_apply_skills_defaults`` auto-fills
        ``setting_sources=["user","project"]`` when ``skills`` is
        non-None — including when ``skills=[]``. That auto-default
        loads ``~/.claude/skills/`` into the system prompt
        listing even though the ``Skill`` tool itself is hidden.
        Forcing ``setting_sources=[]`` is what actually keeps the
        listing empty. The user-reported regression: with only
        ``skills=[]`` set, ``skills: none`` in YAML still showed
        every host skill in the model's output.
        """
        from omnigent.inner.claude_sdk_executor import _resolve_skills_option

        result = _resolve_skills_option("none")
        assert result is not None
        self.assertEqual(result.skills, [])
        self.assertEqual(result.setting_sources, [])

    def test_list_lets_sdk_default_setting_sources(self) -> None:
        """A list of names round-trips and uses the SDK default."""
        from omnigent.inner.claude_sdk_executor import _resolve_skills_option

        result = _resolve_skills_option(["foo", "bar:baz"])
        assert result is not None
        self.assertEqual(result.skills, ["foo", "bar:baz"])
        self.assertIsNone(result.setting_sources)

    def test_unknown_string_returns_none_for_caller_fallback(self) -> None:
        """
        Unknown strings (e.g. malformed config bypass) return
        ``None`` so the caller can fall back to ``"all"``. The
        spec parser already validates, so this is a belt-and-
        suspenders defense at the executor boundary.
        """
        from omnigent.inner.claude_sdk_executor import _resolve_skills_option

        self.assertIsNone(_resolve_skills_option("bogus"))


async def test_databricks_empty_discovery_requires_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from omnigent.models.model_catalog import ModelResolutionError

    cfg = tmp_path / "databricks.cfg"
    cfg.write_text("[example]\nhost = https://example.com\ntoken = example-token\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    client_type = httpx.Client
    requests = []

    def empty_listing(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"model_services": [], "data": []})

    def client_with_transport(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(empty_listing)
        return client_type(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", client_with_transport)
    executor = ClaudeSDKExecutor(
        gateway=True,
        databricks_profile="example",
    )
    with pytest.raises(ModelResolutionError, match="exposes no Claude model services"):
        [event async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "")]
    assert requests


async def _turn_options(executor, config=None):
    """Return the ``ClaudeAgentOptions`` one turn builds, stopping before the CLI starts."""
    captured = {}

    async def capture_options(sdk, *, session_key, options, model):
        captured["options"] = options
        raise RuntimeError("stop after options built")

    with patch.object(executor, "_get_or_create_client_state", side_effect=capture_options):
        with pytest.raises(RuntimeError, match="stop after options built"):
            async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], "", config):
                pass
    return captured["options"]


def _default_executor(**kwargs):
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    return ClaudeSDKExecutor(**kwargs)


def _databricks_gateway_executor(**kwargs):
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.databricks_executor import DatabricksCredentials

    with patch(
        "omnigent.inner.databricks_executor._read_databrickscfg",
        return_value=DatabricksCredentials(
            host="https://example.cloud.databricks.com", token="dapi_test_token"
        ),
    ):
        return ClaudeSDKExecutor(gateway=True, **kwargs)


def _databricks_opus_executor():
    return _databricks_gateway_executor(model="databricks-claude-opus-4-7")


def _databricks_uc_opus_executor():
    return _databricks_gateway_executor(model="system.ai.claude-opus-4-7")


@pytest.mark.parametrize(
    ("settings_text", "expected", "has_api_key_helper"),
    [
        (
            '{"env": {"ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example", "RETRIES": 3}}',
            {"ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example"},
            False,
        ),
        ('{"apiKeyHelper": "printf %s helper-token"}', {}, True),
        ("{not json", {}, False),
        ('{"env": ["ANTHROPIC_BEDROCK_BASE_URL"]}', {}, False),
        (None, {}, False),
    ],
    ids=[
        "string-entries",
        "helper-without-env",
        "malformed-json",
        "env-not-object",
        "missing-file",
    ],
)
def test_claude_user_settings_env_reads_home_settings(
    settings_text: str | None,
    expected: dict[str, str],
    has_api_key_helper: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner.claude_sdk_executor import (
        _claude_user_settings_env,
        _claude_user_settings_env_with_sources,
    )

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    if settings_text is not None:
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text(settings_text)

    assert _claude_user_settings_env() == expected
    assert _claude_user_settings_env_with_sources()[2] is has_api_key_helper


@pytest.mark.parametrize(
    ("make_executor", "skills_filter", "expected_base_url"),
    [
        (_default_executor, "none", "https://gateway.example"),
        (_default_executor, "all", None),
        (_databricks_gateway_executor, "none", None),
    ],
    ids=["no-setting-sources", "cli-loads-user-settings", "omnigent-gateway"],
)
async def test_hermetic_turn_carries_user_settings_env_under_omnigent_env(
    make_executor,
    skills_filter: str,
    expected_base_url: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without setting sources the CLI skips user settings, so the executor passes their env."""
    config_dir = tmp_path / "claude-config"
    config_dir.mkdir()
    user_env = {
        "ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example",
        "CLAUDE_CODE_ENTRYPOINT": "user-settings-entrypoint",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000",
    }
    (config_dir / "settings.json").write_text(json.dumps({"env": user_env}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("OMNIGENT_CLAUDE_CODE_ENTRYPOINT", "omnigent-entrypoint")
    executor = make_executor(skills_filter=skills_filter)

    options = await _turn_options(executor, ExecutorConfig(extra={"max_tokens": 32}))

    assert options.env.get("ANTHROPIC_BEDROCK_BASE_URL") == expected_base_url
    assert options.env["CLAUDE_CODE_ENTRYPOINT"] == "omnigent-entrypoint"
    assert options.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32"


async def test_hermetic_turn_reads_relative_config_dir_from_cli_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "claude-config").mkdir(parents=True)
    (workspace / "claude-config" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example"}})
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "claude-config")
    executor = _default_executor(skills_filter="none", cwd=str(workspace))

    options = await _turn_options(executor)

    assert options.env.get("ANTHROPIC_BEDROCK_BASE_URL") == "https://gateway.example"


@pytest.mark.parametrize(
    ("make_executor", "max_tokens", "expected_thinking"),
    [
        (_default_executor, 32, {"type": "disabled"}),
        (_databricks_opus_executor, 32, {"type": "disabled"}),
        (_default_executor, 1024, {"type": "disabled"}),
        (_default_executor, 1025, None),
        (_databricks_opus_executor, 32000, {"type": "adaptive", "display": "summarized"}),
        (_databricks_uc_opus_executor, 32000, {"type": "adaptive", "display": "summarized"}),
    ],
    ids=[
        "title-cap",
        "title-cap-adaptive-model",
        "largest-cap-without-room",
        "smallest-cap-with-room",
        "large-cap-adaptive-model",
        "large-cap-uc-adaptive-model",
    ],
)
async def test_output_token_cap_reaches_cli_and_keeps_thinking_when_a_budget_fits(
    make_executor, max_tokens: int, expected_thinking: dict[str, str] | None
) -> None:
    options = await _turn_options(
        make_executor(), ExecutorConfig(extra={"max_tokens": max_tokens})
    )

    assert options.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(max_tokens)
    assert options.thinking == expected_thinking


async def test_retry_policy_reaches_cli_options() -> None:
    from omnigent.spec.types import RetryPolicy

    options = await _turn_options(
        _default_executor(retry_policy=RetryPolicy(max_retries=2, timeout_per_request_s=45.5))
    )

    assert options.env["CLAUDE_CODE_MAX_RETRIES"] == "2"
    assert options.env["API_TIMEOUT_MS"] == "45500"
    assert "ANTHROPIC_MAX_RETRIES" not in options.env
    assert "ANTHROPIC_REQUEST_TIMEOUT_SECONDS" not in options.env


def test_sandboxed_retry_policy_reaches_relay_header_deadline(monkeypatch) -> None:
    from omnigent.inner import claude_sdk_executor as claude
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.spec.types import RetryPolicy

    monkeypatch.setattr(claude, "_find_system_claude", lambda: "/bin/claude")
    prepare = Mock(return_value=claude.PreparedClaudeCli("/bin/wrapped", True, sandboxed=True))
    monkeypatch.setattr(claude, "prepare_claude_cli_path", prepare)

    executor = claude.ClaudeSDKExecutor(
        os_env=OSEnvSpec(), retry_policy=RetryPolicy(timeout_per_request_s=45.5)
    )

    assert executor._extra_env["API_TIMEOUT_MS"] == "45500"
    assert prepare.call_args.kwargs["response_header_timeout_seconds"] == 75.5


async def test_turn_without_output_cap_keeps_cli_defaults() -> None:
    options = await _turn_options(_default_executor())

    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in options.env
    assert options.thinking is None


# ---------------------------------------------------------------------------
# Tests: Bundle plugin gating (skill-less bundles emit no --plugin-dir)
# ---------------------------------------------------------------------------


class TestBundlePluginGating(unittest.TestCase):
    def _plugins_for_bundle(self, bundle_dir):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        executor = ClaudeSDKExecutor(
            gateway=True,
            gateway_host="https://gateway.example.com",
            base_url_override="https://gateway.example.com/v1",
            gateway_auth_command="printf token",
            bundle_dir=bundle_dir,
            agent_name="my-agent",
        )

        captured: dict[str, object] = {}

        async def fake_get_or_create_client(sdk, *, session_key, options, model):
            captured["plugins"] = getattr(options, "plugins", None)
            raise RuntimeError("stop after options built")

        async def _t():
            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

        _run(_t())
        return captured["plugins"]

    def test_skill_less_bundle_emits_no_plugin(self):
        # No `skills/` directory -> empty `plugins` and no manifest written
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            self.assertEqual(self._plugins_for_bundle(bundle), [])
            self.assertFalse((bundle / ".claude-plugin" / "plugin.json").exists())

    def test_bundle_with_skills_registers_plugin(self):
        # `skills/` directory -> local plugin for bundle and manifest written
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            skill_dir = bundle / "skills" / "demo"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# demo\n")
            self.assertEqual(
                self._plugins_for_bundle(bundle),
                [{"type": "local", "path": str(bundle)}],
            )
            self.assertTrue((bundle / ".claude-plugin" / "plugin.json").exists())


# ---------------------------------------------------------------------------
# Tests: hermetic (skills=none) launch opts out of claude.ai connectors
# ---------------------------------------------------------------------------


class TestHermeticLaunchConnectorOptOut(unittest.TestCase):
    """
    ``skills: none`` forwards ``setting_sources=[]``, so the CLI never reads a
    project's ``disableClaudeAiConnectors`` opt-out; the launch must carry that
    opt-out itself, while other filters leave connectors to the host settings.
    """

    def _capture_launch_options(self, skills_filter, *, system_cli=True):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        captured = {}

        def _construct():
            if system_cli:
                return ClaudeSDKExecutor(skills_filter=skills_filter)
            with patch(
                "omnigent.inner.claude_sdk_executor._find_system_claude", return_value=None
            ):
                return ClaudeSDKExecutor(skills_filter=skills_filter)

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types()):
            ResultMessage = _ResultMessage
            messages = []

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    super().__init__(options)
                    captured["options"] = options

                async def query(self, prompt, session_id="default"):
                    _FakeSDK.messages = [_ResultMessage(f"claude-{session_id}", "ok")]

                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = _construct()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                    pass

        _run(_t())
        self.assertIn("options", captured, "SDK client was never constructed")
        return captured["options"]

    @staticmethod
    def _launch_settings(options):
        raw = getattr(options, "settings", None)
        return json.loads(raw) if raw else {}

    @staticmethod
    def _launch_env(options):
        return dict(getattr(options, "env", None) or {})

    def test_skills_none_launch_disables_claude_ai_connectors(self):
        options = self._capture_launch_options("none")

        self.assertEqual(options.setting_sources, [])
        self.assertIs(self._launch_settings(options).get("disableClaudeAiConnectors"), True)
        self.assertEqual(self._launch_env(options).get("ENABLE_CLAUDEAI_MCP_SERVERS"), "false")

    def test_skills_none_bundled_cli_fallback_keeps_env_opt_out(self):
        # Without a system claude the SDK runs its bundled CLI; the
        # environment knob must still reach it.
        options = self._capture_launch_options("none", system_cli=False)

        self.assertIsNone(getattr(options, "cli_path", None))
        self.assertEqual(self._launch_env(options).get("ENABLE_CLAUDEAI_MCP_SERVERS"), "false")

    def test_skills_none_user_settings_env_cannot_reenable_connectors(self):
        # A hermetic launch merges the user settings ``env`` block; the
        # executor's opt-out must win over a value set there.
        with patch(
            "omnigent.inner.claude_sdk_executor._claude_user_settings_env",
            return_value={"ENABLE_CLAUDEAI_MCP_SERVERS": "true"},
        ):
            options = self._capture_launch_options("none")

        self.assertEqual(self._launch_env(options).get("ENABLE_CLAUDEAI_MCP_SERVERS"), "false")

    def test_other_filters_leave_connectors_to_host_settings(self):
        for skills_filter in ("all", ["only"]):
            with self.subTest(skills_filter=skills_filter):
                options = self._capture_launch_options(skills_filter)
                self.assertNotIn("disableClaudeAiConnectors", self._launch_settings(options))
                self.assertNotIn("ENABLE_CLAUDEAI_MCP_SERVERS", self._launch_env(options))

    def test_launch_keeps_automatic_compaction_on_over_user_setting(self):
        """A user's autoCompactEnabled: false is read from the settings files the CLI loads."""
        options = self._capture_launch_options("all")

        self.assertIsNone(options.setting_sources)
        self.assertIs(self._launch_settings(options).get("autoCompactEnabled"), True)


# ---------------------------------------------------------------------------
# Tests: StreamEvent-based streaming
# ---------------------------------------------------------------------------


class TestStreamEventStreaming(unittest.TestCase):
    def test_live_clients_are_reused_per_omnigent_session(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        query_calls = []
        connect_calls = []

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types()):
            ResultMessage = _ResultMessage
            messages = []

            class ClaudeSDKClient(_SDKClient):
                async def connect(self):
                    connect_calls.append(self)
                    return

                async def query(self, prompt, session_id="default"):
                    query_calls.append(
                        {
                            "prompt": prompt,
                            "session_id": session_id,
                            "extra_args": getattr(self.options, "extra_args", {}),
                            "tools": getattr(self.options, "tools", None),
                            "allowed_tools": getattr(self.options, "allowed_tools", None),
                            "env": getattr(self.options, "env", None),
                        }
                    )
                    result_session_id = (
                        session_id
                        if str(session_id).startswith("claude-")
                        else f"claude-{session_id}"
                    )
                    _FakeSDK.messages = [_ResultMessage(result_session_id, f"result for {prompt}")]

                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                session_a = [{"role": "user", "content": "hello", "session_id": "session-a"}]
                session_b = [{"role": "user", "content": "bonjour", "session_id": "session-b"}]

                events_a1 = [e async for e in executor.run_turn(session_a, [], "")]
                events_b1 = [e async for e in executor.run_turn(session_b, [], "")]
                events_a2 = [e async for e in executor.run_turn(session_a, [], "")]

            self.assertEqual(query_calls[0]["session_id"], "session-a")
            # ``--bare`` was previously included to suppress host config
            # leakage. It was dropped because bare mode also kills
            # CLAUDE.md auto-discovery, plugin sync, and skill loading —
            # which the spec's ``skills:`` field is the proper knob for.
            self.assertEqual(
                query_calls[0]["extra_args"],
                {"no-session-persistence": None, "replay-user-messages": None},
            )
            # Skill remains available for configured skills; ToolSearch
            # keeps large MCP definitions deferred until they are needed.
            self.assertEqual(query_calls[0]["tools"], ["Skill", "ToolSearch"])
            self.assertEqual(query_calls[0]["env"]["ENABLE_TOOL_SEARCH"], "true")
            self.assertEqual(query_calls[0]["allowed_tools"], [])
            self.assertEqual(query_calls[1]["session_id"], "session-b")
            self.assertEqual(query_calls[2]["session_id"], "session-a")
            self.assertEqual(len(connect_calls), 2)
            self.assertEqual(len(executor._clients), 2)
            self.assertEqual(events_a1[-1].response, "result for hello")
            self.assertEqual(events_b1[-1].response, "result for bonjour")
            self.assertEqual(events_a2[-1].response, "result for hello")

        _run(_t())

    def test_prompt_preset_preserves_instructions_and_tool_restrictions(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
        from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

        captured_options = {}

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types(), _SDKTools):
            ResultMessage = _ResultMessage
            messages = []

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    captured_options["tools"] = getattr(options, "tools", None)
                    captured_options["allowed_tools"] = getattr(options, "allowed_tools", None)
                    captured_options["system_prompt"] = options.system_prompt

                async def query(self, prompt, session_id="default"):
                    _FakeSDK.messages = [_ResultMessage(session_id, "done")]

                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t(preset):
            # Explicit ``sandbox=none`` so the test runs on any
            # platform. The default ``OSEnvSandboxSpec.type`` is
            # ``"linux_bwrap"``; without this override,
            # ``resolve_sandbox`` calls into the bwrap backend and
            # raises on macOS even though the test isn't exercising
            # sandbox behavior.
            executor = ClaudeSDKExecutor(
                system_prompt_preset=preset,
                os_env=OSEnvSpec(
                    type="caller_process",
                    sandbox=OSEnvSandboxSpec(type="none"),
                ),
            )
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hi", "session_id": "session-a"}],
                        [
                            {
                                "name": "sleep",
                                "description": "sleep",
                                "parameters": {"type": "object"},
                            }
                        ],
                        "Resolve this bug.",
                    )
                ]
            # OS operations route through sys_os_* MCP tools, not SDK
            # built-ins. Skill and ToolSearch do not widen OS access.
            self.assertEqual(captured_options["tools"], ["Skill", "ToolSearch"])
            self.assertIn("mcp__omnigent__sleep", captured_options["allowed_tools"])
            self.assertNotIn("Bash", captured_options["allowed_tools"])
            self.assertIsInstance(events[-1], TurnComplete)
            prompt = captured_options["system_prompt"]
            if preset:
                self.assertEqual(prompt["type"], "preset")
                self.assertEqual(prompt["preset"], "claude_code")
                prompt = prompt["append"]
            self.assertTrue(prompt.startswith("Resolve this bug."))
            self.assertIn("mcp__omnigent__<tool_name>", prompt)

        for preset in (None, "claude_code"):
            with self.subTest(preset=preset):
                _run(_t(preset))

        with self.assertRaisesRegex(ValueError, "system_prompt_preset"):
            ClaudeSDKExecutor(system_prompt_preset="unknown")

    def test_mcp_only_session_keeps_discovery_tools_without_native_os_tools(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        captured_options = {}

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types(), _SDKTools):
            ResultMessage = _ResultMessage
            messages = []

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    captured_options["tools"] = getattr(options, "tools", None)
                    captured_options["allowed_tools"] = getattr(options, "allowed_tools", None)

                async def query(self, prompt, session_id="default"):
                    _FakeSDK.messages = [_ResultMessage(session_id, "done")]

                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hi", "session_id": "session-a"}],
                        [
                            {
                                "name": "sleep",
                                "description": "sleep",
                                "parameters": {"type": "object"},
                            }
                        ],
                        "",
                    )
                ]
            # Default ``skills_filter="all"`` exposes the ``Skill`` tool
            # through the Claude SDK plugin mechanism. ToolSearch defers
            # MCP definitions until needed. The OS tools
            # (Bash/Read/Edit/Write/Glob/Grep) stay absent — that's
            # what this test pins. Neither base tool widens the FS attack
            # surface.
            self.assertEqual(captured_options["tools"], ["Skill", "ToolSearch"])
            self.assertEqual(captured_options["allowed_tools"], ["mcp__omnigent__sleep"])
            self.assertIsInstance(events[-1], TurnComplete)

        _run(_t())

    def test_session_send_tool_is_exposed_via_mcp(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        captured_options = {}

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types(), _SDKTools):
            ResultMessage = _ResultMessage
            messages = []

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    captured_options["allowed_tools"] = getattr(options, "allowed_tools", None)
                    captured_options["system_prompt"] = getattr(options, "system_prompt", None)

                async def query(self, prompt, session_id="default"):
                    _FakeSDK.messages = [_ResultMessage(session_id, "done")]

                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hi", "session_id": "session-a"}],
                        [
                            {
                                "name": "sys_session_send",
                                "description": "Send into session",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "tool": {"type": "string"},
                                        "session": {"type": "string"},
                                        "args": {"type": "object"},
                                    },
                                },
                            }
                        ],
                        "Delegate through `sys_session_send`.",
                    )
                ]
            self.assertIn("mcp__omnigent__sys_session_send", captured_options["allowed_tools"])
            self.assertIn(
                "use `mcp__omnigent__sys_session_send` when instructions say `sys_session_send`",
                captured_options["system_prompt"],
            )
            self.assertIsInstance(events[-1], TurnComplete)

        _run(_t())

    @pytest.mark.usefixtures("scripted_sdk_cli")
    def test_crashed_session_refuses_future_turns(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _FakeSDK(_sdk_types()):
            class ClaudeSDKClient(_SDKClient):
                async def query(self, prompt, session_id="default"):
                    raise RuntimeError("claude subprocess crashed")

                async def receive_response(self):
                    if False:
                        yield None

        async def _t():
            executor = ClaudeSDKExecutor()
            messages = [{"role": "user", "content": "hello", "session_id": "session-a"}]
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                first_events = [e async for e in executor.run_turn(messages, [], "")]
                second_events = [e async for e in executor.run_turn(messages, [], "")]

            self.assertIsInstance(first_events[0], ExecutorError)
            self.assertIn("claude subprocess crashed", first_events[0].message)
            self.assertIsInstance(second_events[0], ExecutorError)
            self.assertIn("cannot continue in this Session", second_events[0].message)
            self.assertIn("claude subprocess crashed", second_events[0].message)
            self.assertIn("session-a", executor._crashed_sessions)

        _run(_t())

    @pytest.mark.usefixtures("scripted_sdk_cli")
    def test_cancelled_turn_evicts_wedged_client(self):
        """A cancelled turn evicts the cached client so resume can recover (#2109).

        ``asyncio.CancelledError`` is a ``BaseException``, so the idle-watchdog
        cancel bypasses run_turn's ``except Exception`` boundary and the
        wedged client used to stay cached.
        """
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        created = []
        wedge_reached = asyncio.Event()

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK(_sdk_types()):
            ResultMessage = _ResultMessage

            class ClaudeSDKClient(_SDKClient):
                def __init__(self, options, transport=None):
                    self.options = options
                    self.index = len(created)
                    created.append(self)

                async def receive_response(self):
                    if self.index == 0:
                        # First client wedges like a stuck tool: no events.
                        wedge_reached.set()
                        await asyncio.Event().wait()
                    yield _ResultMessage("claude-session-a", "recovered")

        async def _t():
            executor = ClaudeSDKExecutor()
            messages = [{"role": "user", "content": "hello", "session_id": "session-a"}]
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):

                async def _consume():
                    return [e async for e in executor.run_turn(messages, [], "")]

                turn = asyncio.ensure_future(_consume())
                await asyncio.wait_for(wedge_reached.wait(), timeout=5)
                turn.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await turn

                # Evicted without a crash mark so the next turn rebuilds
                # a fresh client.
                self.assertEqual(executor._clients, {})
                self.assertNotIn("session-a", executor._crashed_sessions)

                events = [e async for e in executor.run_turn(messages, [], "")]

            self.assertEqual(len(created), 2)
            self.assertIsInstance(events[-1], TurnComplete)
            self.assertEqual(events[-1].response, "recovered")

        _run(_t())

    def test_close_session_disconnects_live_client(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ClaudeClientState

        disconnect = AsyncMock()
        client = type("Client", (), {"disconnect": disconnect})()

        async def _t():
            executor = ClaudeSDKExecutor()
            executor._clients["session-a"] = _ClaudeClientState(client=client, model=None)
            await executor.close_session("session-a")
            disconnect.assert_awaited_once_with()
            self.assertEqual(executor._clients, {})

        _run(_t())

    def _interrupt_query_then_follow_up(
        self, *, compacts: bool, replace_before_unwind: bool = False
    ):
        """Interrupt a running query, optionally after a CLI compaction, then send a follow-up."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        queries: list[object] = []
        connect_calls: list[object] = []
        disconnect = AsyncMock()
        interrupt_calls: list[object] = []
        query_started = asyncio.Event()
        unwind_released = asyncio.Event()
        retired = []

        class _ResultMessage:
            def __init__(self, session_id, result, usage=None):
                self.session_id = session_id
                self.result = result
                self.usage = usage

        class _SystemMessage:
            subtype = "status"
            data = {"status": "compacting"}

        class _FakeSDK(_sdk_types()):
            ResultMessage = _ResultMessage
            SystemMessage = _SystemMessage

            class ClaudeSDKClient(_SDKClient):
                async def connect(self):
                    connect_calls.append(self)
                    self.result_ready = asyncio.Event()
                    self.disconnected = False

                async def query(self, prompt, session_id="default"):
                    queries.append(prompt)
                    query_started.set()
                    if len(queries) > 1:
                        self.result_ready.set()

                async def receive_response(self):
                    if compacts and len(queries) == 1:
                        yield _SystemMessage()
                    await self.result_ready.wait()
                    if replace_before_unwind and len(queries) == 1:
                        await unwind_released.wait()
                    # The interrupted query reports the usage of its model calls; the
                    # first follow-up ends without assistant text.
                    yield _ResultMessage(
                        "claude-session-a",
                        [None, None, "THANKS"][len(queries) - 1],
                        usage={"input_tokens": 2641, "output_tokens": 512}
                        if len(queries) == 1
                        else None,
                    )

                async def interrupt(self):
                    interrupt_calls.append(self)
                    self.result_ready.set()

                async def disconnect(self):
                    self.disconnected = True
                    await disconnect()

        async def _t():
            executor = ClaudeSDKExecutor()
            history = [
                {"role": "user", "content": "Write a long essay.", "session_id": "session-a"}
            ]
            first_turn = None
            try:
                with patch(
                    "omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK
                ):

                    async def _collect(messages):
                        return [e async for e in executor.run_turn(messages, [], "")]

                    early_follow_up = []
                    first_turn = asyncio.create_task(_collect(history))
                    await query_started.wait()
                    self.assertTrue(await executor.interrupt_session("session-a"))
                    self.assertTrue(await executor.interrupt_session("session-a"))
                    if replace_before_unwind:
                        original = executor._clients.pop("session-a")
                        retired.append(original)
                        history.extend(
                            [
                                {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
                                {
                                    "role": "user",
                                    "content": "Summarize instead.",
                                    "session_id": "session-a",
                                },
                            ]
                        )
                        early_follow_up.append(await _collect(list(history)))
                        unwind_released.set()
                    first_events = await first_turn

                    if not replace_before_unwind:
                        history.append({"role": "user", "content": INTERRUPTION_MARKER_TEXT})
                    follow_up_events = early_follow_up
                    remaining = (
                        ("Thanks.",)
                        if replace_before_unwind
                        else ("Summarize instead.", "Thanks.")
                    )
                    for text in remaining:
                        history.append(
                            {"role": "user", "content": text, "session_id": "session-a"}
                        )
                        follow_up_events.append(await _collect(list(history)))
                await asyncio.gather(*executor._cancel_close_tasks)
                return first_events, follow_up_events
            finally:
                unwind_released.set()
                if first_turn is not None and not first_turn.done():
                    first_turn.cancel()
                    await asyncio.gather(first_turn, return_exceptions=True)
                for state in retired:
                    await state.client.disconnect()

        first_events, follow_up_events = _run(_t())
        return first_events, follow_up_events, queries, connect_calls, interrupt_calls, disconnect

    @pytest.mark.usefixtures("scripted_sdk_cli")
    def test_interrupted_query_keeps_session_for_next_turn(self):
        """An interrupted query ends as cancelled and the next query resumes the same client.

        The cancelled turn keeps the usage that the interrupted query reports, as its model
        calls were spent.
        """
        first_events, follow_up_events, queries, connect_calls, interrupt_calls, disconnect = (
            self._interrupt_query_then_follow_up(compacts=False)
        )

        self.assertIsInstance(first_events[-1], TurnCancelled)
        self.assertEqual(first_events[-1].usage["input_tokens"], 2641)
        self.assertEqual(first_events[-1].usage["output_tokens"], 512)
        self.assertIsNotNone(first_events[-1].runtime_connection)
        for events in follow_up_events:
            self.assertIs(events[-1].runtime_connection, first_events[-1].runtime_connection)
        self.assertEqual(len(interrupt_calls), 1)
        self.assertEqual(len(connect_calls), 1)
        disconnect.assert_not_awaited()
        self.assertEqual(queries[1], f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead.")
        self.assertNotIn(INTERRUPTION_MARKER_TEXT, queries[2])
        self.assertTrue(queries[2].endswith("Thanks."))
        self.assertFalse(follow_up_events[0][-1].response)
        self.assertEqual(follow_up_events[1][-1].response, "THANKS")

    @pytest.mark.usefixtures("scripted_sdk_cli")
    def test_interrupted_query_that_compacted_replays_history_in_new_client(self):
        """A compaction the server never received is not resumed; the next turn replays history."""
        for replace_before_unwind in (False, True):
            with self.subTest(replace_before_unwind=replace_before_unwind):
                first_events, follow_up_events, queries, connect_calls, _, _ = (
                    self._interrupt_query_then_follow_up(
                        compacts=True, replace_before_unwind=replace_before_unwind
                    )
                )

                self.assertIsInstance(first_events[-1], TurnCancelled)
                self.assertEqual(len(connect_calls), 2)
                self.assertFalse(connect_calls[1].disconnected)
                self.assertIsNotNone(first_events[-1].runtime_connection)
                self.assertIsNotNone(follow_up_events[0][-1].runtime_connection)
                self.assertNotEqual(
                    first_events[-1].runtime_connection.id,
                    follow_up_events[0][-1].runtime_connection.id,
                )
                self.assertIs(
                    follow_up_events[0][-1].runtime_connection,
                    follow_up_events[1][-1].runtime_connection,
                )
                self.assertIn("Conversation so far:", queries[1])
                self.assertIn("Write a long essay.", queries[1])
                self.assertNotIn(INTERRUPTION_MARKER_TEXT, queries[2])
                self.assertIsInstance(follow_up_events[-1][-1], TurnComplete)

    @pytest.mark.usefixtures("scripted_sdk_cli")
    def test_interrupt_session_closes_when_interrupt_fails(self):
        """A failed interrupt drops the session so a still-running query cannot be resumed."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ClaudeClientState

        async def fail_interrupt():
            raise RuntimeError("boom")

        client = type("Client", (), {"interrupt": fail_interrupt})()

        async def _t():
            executor = ClaudeSDKExecutor()
            executor._clients["session-a"] = _ClaudeClientState(client=client, model=None)
            with patch.object(executor, "close_session", new=AsyncMock()) as close_session:
                interrupted = await executor.interrupt_session("session-a")

            self.assertTrue(interrupted)
            close_session.assert_awaited_once_with("session-a", expected_client=client)

        _run(_t())

    def test_close_disconnects_all_live_clients(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ClaudeClientState
        from omnigent.inner.claude_sdk_key_file import PrivateStaticKeyFile

        async def _t(cleanup_failure):
            disconnect_a = AsyncMock()
            disconnect_b = AsyncMock()
            client_a = type("Client", (), {"disconnect": disconnect_a})()
            client_b = type("Client", (), {"disconnect": disconnect_b})()
            key_file = PrivateStaticKeyFile("dummy-shutdown-key")
            relay = SimpleNamespace(close=Mock())
            shim = SimpleNamespace(aclose=AsyncMock())
            executor = ClaudeSDKExecutor()
            executor._gateway_shim = shim
            executor._clients["session-a"] = _ClaudeClientState(
                client=client_a, model=None, static_key_file=key_file, mcp_relay=relay
            )
            executor._clients["session-b"] = _ClaudeClientState(client=client_b, model=None)
            operation = cleanup_failure or "unlink"
            remove = getattr(Path, operation)

            def refuse(path, *args, **kwargs):
                target = key_file.path if operation == "unlink" else key_file.directory
                if cleanup_failure and path == target:
                    raise PermissionError("locked dummy-shutdown-key")
                return remove(path, *args, **kwargs)

            try:
                with (
                    patch.object(Path, operation, autospec=True, side_effect=refuse),
                    patch("omnigent.inner.claude_sdk_key_file.logger.warning") as warning,
                ):
                    await executor.close()
                    disconnect_a.assert_awaited_once_with()
                    disconnect_b.assert_awaited_once_with()
                    relay.close.assert_called_once_with()
                    shim.aclose.assert_awaited_once_with()
                    self.assertIsNone(executor._gateway_shim)
                    self.assertEqual(executor._clients, {})
                    self.assertEqual(warning.call_count, int(cleanup_failure is not None))
                    self.assertNotIn("dummy-shutdown-key", repr(warning.call_args_list))
                    self.assertEqual(key_file.directory.exists(), cleanup_failure is not None)
            finally:
                key_file.close()
            self.assertFalse(key_file.directory.exists())

        for cleanup_failure in (None, "unlink", "rmdir"):
            with self.subTest(cleanup_failure=cleanup_failure):
                _run(_t(cleanup_failure))

    def test_close_releases_relay_after_disconnect_failure_or_cancellation(self):
        from omnigent.inner.claude_sdk_executor import (
            ClaudeSDKExecutor,
            PreparedClaudeCli,
            _ClaudeClientState,
        )

        async def scenario(cancel: bool) -> None:
            root = Path(tempfile.mkdtemp(prefix="claude-close-test-"))
            runtime = root / "runtime"
            runtime.mkdir()
            (runtime / "cli-settings.json").write_text("synthetic relay settings")
            relay = SimpleNamespace(stop=Mock())
            shim = SimpleNamespace(aclose=AsyncMock())
            entered = asyncio.Event()
            release = asyncio.Event()

            async def disconnect_first() -> None:
                if cancel:
                    entered.set()
                    await release.wait()
                else:
                    raise RuntimeError("disconnect failed")

            first = SimpleNamespace(disconnect=AsyncMock(side_effect=disconnect_first))
            second = SimpleNamespace(disconnect=AsyncMock())
            executor = ClaudeSDKExecutor()
            executor._gateway_shim = shim
            executor._prepared_cli = PreparedClaudeCli(
                cli_path=None,
                enable_native_tools=False,
                _egress_handle=relay,
                _runtime_tmpdir=runtime,
            )
            executor._clients["first"] = _ClaudeClientState(client=first, model=None)
            executor._clients["second"] = _ClaudeClientState(client=second, model=None)
            try:
                with patch.object(executor, "_force_close_client", new_callable=AsyncMock):
                    if cancel:
                        shutdown = asyncio.create_task(executor.close())
                        await entered.wait()
                        shutdown.cancel()
                        release.set()
                        with self.assertRaises(asyncio.CancelledError):
                            await shutdown
                    else:
                        with self.assertRaisesRegex(RuntimeError, "disconnect failed"):
                            await executor.close()
                second.disconnect.assert_awaited_once_with()
                shim.aclose.assert_awaited_once_with()
                relay.stop.assert_called_once_with()
                self.assertFalse(runtime.exists())
                self.assertEqual(executor._clients, {})
            finally:
                shutil.rmtree(root, ignore_errors=True)

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                _run(scenario(cancel))

    def test_close_session_force_closes_on_loop_mismatch(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ClaudeClientState

        client = type("Client", (), {})()
        client.disconnect = AsyncMock()

        async def _t():
            executor = ClaudeSDKExecutor()
            executor._clients["session-a"] = _ClaudeClientState(
                client=client,
                model=None,
                loop=object(),
                task=None,
            )
            with patch.object(executor, "_force_close_client", new=AsyncMock()) as force_close:
                await executor.close_session("session-a")
            client.disconnect.assert_not_awaited()
            force_close.assert_awaited_once_with(client)
            self.assertEqual(executor._clients, {})

        _run(_t())

    def test_text_deltas_yield_text_chunks(self):
        from claude_agent_sdk.types import (
            ClaudeAgentOptions as SDKClaudeAgentOptions,
        )
        from claude_agent_sdk.types import (
            ResultMessage as SDKResultMessage,
        )
        from claude_agent_sdk.types import (
            StreamEvent as SDKStreamEvent,
        )

        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _Sentinel:
            pass

        class _FakeSDK(_sdk_types()):
            AssistantMessage = _Sentinel
            UserMessage = _Sentinel
            SystemMessage = _Sentinel
            StreamEvent = SDKStreamEvent
            ResultMessage = SDKResultMessage
            ClaudeAgentOptions = SDKClaudeAgentOptions
            messages = [
                SDKStreamEvent(
                    uuid="u1",
                    session_id="s1",
                    event={
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "Hello"},
                    },
                ),
                SDKStreamEvent(
                    uuid="u2",
                    session_id="s1",
                    event={
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": " world"},
                    },
                ),
                SDKResultMessage(
                    subtype="result",
                    session_id="s1",
                    result="Hello world",
                    total_cost_usd=0.0,
                    duration_ms=100,
                    duration_api_ms=80,
                    is_error=False,
                    num_turns=1,
                ),
            ]

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "hi"}],
                        [],
                        "",
                    )
                ]
            chunks = [e for e in events if isinstance(e, TextChunk)]
            self.assertEqual(len(chunks), 2)
            self.assertEqual(chunks[0].text, "Hello")
            self.assertEqual(chunks[1].text, " world")
            self.assertIsInstance(events[-1], TurnComplete)
            self.assertEqual(events[-1].response, "Hello world")

        _run(_t())

    def test_tool_use_assembly_yields_tool_call_request_with_args(self):
        """
        A streaming turn that contains a ``content_block_start`` tool_use
        event plus a subsequent ``AssistantMessage`` with the assembled
        ``ToolUseBlock.input`` must yield exactly one
        :class:`ToolCallRequest` carrying the assembled args.

        Regression pin: the streaming path used to emit
        ``ToolCallRequest(name=..., args={})`` at ``content_block_start``,
        before Claude had streamed the ``input_json_delta`` events. The
        REPL then rendered tool calls as ``⏵ Bash()`` with no visible
        command because the args summary saw an empty dict. The fix
        defers the emission to the ``AssistantMessage`` branch where
        ``tool_block.input`` is populated.

        The test fails pre-fix at the args assertion below:
        ``reqs[0].args`` is ``{}``, not ``{"command": "ls -la"}``.
        """
        # Real types from the SDK so the production
        # ``isinstance(message, sdk.AssistantMessage)`` and
        # ``isinstance(block, sdk.ToolUseBlock)`` checks fire. A
        # MagicMock / _Sentinel would silently bypass both branches
        # and the test would pass vacuously with zero emissions.
        from claude_agent_sdk.types import (
            AssistantMessage as SDKAssistantMessage,
        )
        from claude_agent_sdk.types import (
            ClaudeAgentOptions as SDKClaudeAgentOptions,
        )
        from claude_agent_sdk.types import (
            ResultMessage as SDKResultMessage,
        )
        from claude_agent_sdk.types import (
            StreamEvent as SDKStreamEvent,
        )
        from claude_agent_sdk.types import (
            ToolUseBlock as SDKToolUseBlock,
        )

        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _Sentinel:
            pass

        class _FakeSDK(_sdk_types()):
            AssistantMessage = SDKAssistantMessage
            UserMessage = _Sentinel
            SystemMessage = _Sentinel
            StreamEvent = SDKStreamEvent
            ResultMessage = SDKResultMessage
            ClaudeAgentOptions = SDKClaudeAgentOptions
            TextBlock = _Sentinel
            ThinkingBlock = _Sentinel
            ToolUseBlock = SDKToolUseBlock
            ToolResultBlock = _Sentinel
            messages = [
                # Live SDK order: tool_use block_start fires before
                # Claude has streamed the full ``input_json_delta``
                # sequence. The production path now only tracks the
                # tool id here — it does NOT emit ToolCallRequest
                # yet. Keeping this event in the fixture ensures a
                # future regression that re-introduces the early
                # emission fails the ``len(reqs) == 1`` check below.
                SDKStreamEvent(
                    uuid="u1",
                    session_id="s1",
                    event={
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": "tool_1",
                            "name": "Bash",
                            "input": {},
                        },
                    },
                ),
                # Full AssistantMessage after input deltas have
                # assembled — this is where ``tool_block.input`` is
                # populated and the ToolCallRequest must fire.
                SDKAssistantMessage(
                    content=[
                        SDKToolUseBlock(
                            id="tool_1",
                            name="Bash",
                            input={"command": "ls -la"},
                        ),
                    ],
                    model="claude-sonnet-4",
                ),
                SDKResultMessage(
                    subtype="result",
                    session_id="s1",
                    result="",
                    total_cost_usd=0.0,
                    duration_ms=100,
                    duration_api_ms=80,
                    is_error=False,
                    num_turns=1,
                ),
            ]

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "run ls"}],
                        [],
                        "",
                    )
                ]
            reqs = [e for e in events if isinstance(e, ToolCallRequest)]
            # 1 = exactly one emission. A value of 2 would mean the
            # early (empty-args) emission was re-introduced alongside
            # the AssistantMessage one; 0 would mean the new path
            # silently dropped the emission.
            self.assertEqual(len(reqs), 1)
            self.assertEqual(reqs[0].name, "Bash")
            # The specific regression: args must be the assembled dict
            # from ``tool_block.input``, not ``{}``. Pre-fix this was
            # ``{}`` and downstream rendered ``⏵ Bash()``.
            self.assertEqual(reqs[0].args, {"command": "ls -la"})

        _run(_t())

    def test_tool_result_error_yields_tool_call_complete_error(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _ToolUseBlock:
            def __init__(self, id, name, input):
                self.id = id
                self.name = name
                self.input = input

        class _ToolResultBlock:
            def __init__(self, tool_use_id, content, is_error):
                self.tool_use_id = tool_use_id
                self.content = content
                self.is_error = is_error

        class _AssistantMessage:
            def __init__(self, content):
                self.content = content

        class _UserMessage:
            def __init__(self, content):
                self.content = content

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK:
            AssistantMessage = _AssistantMessage
            UserMessage = _UserMessage
            SystemMessage = type("SystemMessage", (), {})
            ResultMessage = _ResultMessage
            ToolUseBlock = _ToolUseBlock
            ToolResultBlock = _ToolResultBlock
            TextBlock = type("TextBlock", (), {})
            ThinkingBlock = type("ThinkingBlock", (), {})
            ClaudeAgentOptions = _sdk_types().ClaudeAgentOptions
            messages = [
                _AssistantMessage([_ToolUseBlock("tool_1", "fail", {})]),
                _UserMessage(
                    [
                        _ToolResultBlock(
                            "tool_1",
                            [{"type": "text", "text": '{"error": "boom"}'}],
                            True,
                        )
                    ]
                ),
                _ResultMessage("s1", "done"),
            ]

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "run fail"}],
                        [],
                        "",
                    )
                ]
            tool_events = [e for e in events if isinstance(e, ToolCallComplete)]
            self.assertEqual(len(tool_events), 1)
            self.assertEqual(tool_events[0].status, ToolCallStatus.ERROR)
            self.assertEqual(tool_events[0].error, "boom")

        _run(_t())

    def test_tool_result_blocked_yields_blocked_status(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        class _ToolUseBlock:
            def __init__(self, id, name, input):
                self.id = id
                self.name = name
                self.input = input

        class _ToolResultBlock:
            def __init__(self, tool_use_id, content, is_error):
                self.tool_use_id = tool_use_id
                self.content = content
                self.is_error = is_error

        class _AssistantMessage:
            def __init__(self, content):
                self.content = content

        class _UserMessage:
            def __init__(self, content):
                self.content = content

        class _ResultMessage:
            def __init__(self, session_id, result):
                self.session_id = session_id
                self.result = result

        class _FakeSDK:
            AssistantMessage = _AssistantMessage
            UserMessage = _UserMessage
            SystemMessage = type("SystemMessage", (), {})
            ResultMessage = _ResultMessage
            ToolUseBlock = _ToolUseBlock
            ToolResultBlock = _ToolResultBlock
            TextBlock = type("TextBlock", (), {})
            ThinkingBlock = type("ThinkingBlock", (), {})
            ClaudeAgentOptions = _sdk_types().ClaudeAgentOptions
            messages = [
                _AssistantMessage([_ToolUseBlock("tool_1", "blocked_tool", {})]),
                _UserMessage(
                    [
                        _ToolResultBlock(
                            "tool_1",
                            [{"type": "text", "text": '{"blocked": true, "reason": "Nope"}'}],
                            True,
                        )
                    ]
                ),
                _ResultMessage("s1", "done"),
            ]

            class ClaudeSDKClient(_SDKClient):
                async def receive_response(self):
                    for message in _FakeSDK.messages:
                        yield message

        async def _t():
            executor = ClaudeSDKExecutor()
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
                events = [
                    e
                    async for e in executor.run_turn(
                        [{"role": "user", "content": "run blocked"}],
                        [],
                        "",
                    )
                ]
            tool_events = [e for e in events if isinstance(e, ToolCallComplete)]
            self.assertEqual(len(tool_events), 1)
            self.assertEqual(tool_events[0].status, ToolCallStatus.BLOCKED)
            self.assertEqual(tool_events[0].error, "Nope")

        _run(_t())


# ---------------------------------------------------------------------------
# Tests: _unset_env_var context manager
# ---------------------------------------------------------------------------


def test_unset_env_var_removes_and_restores(monkeypatch):
    """Env var present before ``with`` is absent during, restored after."""
    from omnigent.inner.claude_sdk_executor import _unset_env_var

    monkeypatch.setenv("CLAUDECODE", "parent-value")
    with _unset_env_var("CLAUDECODE"):
        assert "CLAUDECODE" not in os.environ
    assert os.environ["CLAUDECODE"] == "parent-value"


def test_unset_env_var_noop_when_unset(monkeypatch):
    """When env var is not set before ``with``, block runs cleanly and key stays unset."""
    from omnigent.inner.claude_sdk_executor import _unset_env_var

    monkeypatch.delenv("CLAUDECODE", raising=False)
    with _unset_env_var("CLAUDECODE"):
        assert "CLAUDECODE" not in os.environ
    assert "CLAUDECODE" not in os.environ


def test_unset_env_var_restores_on_exception(monkeypatch):
    """Restoration must still happen when the block raises."""
    from omnigent.inner.claude_sdk_executor import _unset_env_var

    monkeypatch.setenv("CLAUDECODE", "original")
    with pytest.raises(RuntimeError, match="boom"):
        with _unset_env_var("CLAUDECODE"):
            assert "CLAUDECODE" not in os.environ
            raise RuntimeError("boom")
    assert os.environ["CLAUDECODE"] == "original"


def test_databricks_model_without_routing_raises() -> None:
    """``databricks-*`` model with ``gateway=False`` raises ``ValueError``.

    Without the guard the executor silently hits ``api.anthropic.com``
    and surfaces a confusing "model not found" error.
    """
    import pytest

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    with pytest.raises(ValueError, match="Databricks-hosted model"):
        ClaudeSDKExecutor(
            model="databricks-claude-sonnet-4-6",
            gateway=False,
        )


def test_non_databricks_model_without_routing_does_not_raise() -> None:
    """Non-``databricks-*`` model with ``gateway=False`` must not raise.

    Ensures the guard only fires on the ``databricks-`` prefix.
    """
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(
        model="claude-3-5-sonnet-20241022",
        gateway=False,
    )
    assert not executor._gateway


# ---------------------------------------------------------------------------
# ANTHROPIC_API_KEY stripping during connect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "helper_command,is_windows,strip_transport",
    [
        pytest.param(None, False, False, id="subscription"),
        pytest.param("printf %s dummy-connect-key", True, True, id="windows-static"),
        pytest.param("dummy-auth print-token", True, False, id="windows-dynamic"),
        pytest.param("printf %s dummy-connect-key", False, False, id="posix-static"),
    ],
)
async def test_anthropic_api_key_stripped_during_connect(
    monkeypatch, helper_command, is_windows, strip_transport
):
    """Strip connection credentials while preserving parent and other helper paths."""
    from omnigent.inner import claude_sdk_executor as ex

    _, static_api_key = ex._platform_safe_api_key_helper(helper_command, is_windows=is_windows)
    transport_env = {
        "HARNESS_CLAUDE_SDK_API_KEY_HELPER": helper_command or "dummy-unused-helper",
        "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND": "printf %s dummy-parent-gateway-key",
    }
    connect_env: dict[str, str] = {}

    class _StubClient:
        """Minimal client whose connect() captures os.environ."""

        def __init__(self, options, transport=None):
            """Store options for protocol compliance.

            :param options: SDK options object (unused by stub).
            """
            self.options = options
            self._query = None
            self._transport = None

        async def connect(self) -> None:
            """Capture the credential fields from the SDK's merged child environment."""
            child_env = {**os.environ, **self.options.env}
            for name in (
                *transport_env,
                "ANTHROPIC_API_KEY",
                "CLAUDECODE",
                "HARNESS_CLAUDE_SDK_CWD",
            ):
                if name in child_env:
                    connect_env[name] = child_env[name]

        async def disconnect(self) -> None:
            """No-op disconnect."""

    class _StubSDK:
        """Minimal SDK whose ClaudeSDKClient captures env during connect."""

        ClaudeSDKClient = _StubClient

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret")
    monkeypatch.setenv("CLAUDECODE", "parent-value")
    monkeypatch.setenv("HARNESS_CLAUDE_SDK_CWD", "dummy-parent-workspace")
    for name, value in transport_env.items():
        monkeypatch.setenv(name, value)

    executor = ex.ClaudeSDKExecutor()
    from claude_agent_sdk import ClaudeAgentOptions

    options = ClaudeAgentOptions()
    try:
        await executor._get_or_create_client(
            _StubSDK,  # type: ignore[arg-type]
            session_key="test-session",
            options=options,
            model=None,
            static_api_key=static_api_key,
        )
    finally:
        await executor.close()

    # Both keys must be absent at the moment connect() ran.
    assert "ANTHROPIC_API_KEY" not in connect_env, (
        "ANTHROPIC_API_KEY leaked into connect() -- subscription auth bypassed"
    )
    assert "CLAUDECODE" not in connect_env, (
        "CLAUDECODE leaked into connect() -- nested-session error risk"
    )
    # Both are restored after _get_or_create_client returns.
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-test-secret"
    assert os.environ["CLAUDECODE"] == "parent-value"
    assert connect_env["HARNESS_CLAUDE_SDK_CWD"] == "dummy-parent-workspace"
    for name, value in transport_env.items():
        if strip_transport:
            assert name not in connect_env, f"{name} leaked into the Windows static-key child"
        else:
            assert connect_env[name] == value
        assert os.environ[name] == value


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize(
    "handover,outcome",
    [
        pytest.param("current", "error", id="current-error"),
        pytest.param("current", "cancel", id="current-cancel"),
        pytest.param("ready", "error", id="replaced-error"),
        pytest.param("ready", "cancel", id="replaced-cancel"),
        pytest.param("ready", "terminal", id="replaced-terminal-error"),
        pytest.param("ready", "auth", id="replaced-auth-error"),
        pytest.param("closing", "error", id="replaced-during-close"),
    ],
)
async def test_retired_turn_cannot_close_or_crash_its_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, handover: str, outcome: str
) -> None:
    from claude_agent_sdk.types import ResultMessage, StreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    reached, finish = asyncio.Event(), asyncio.Event()
    closing, release_close = asyncio.Event(), asyncio.Event()

    class SDK(_sdk_types()):
        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                yield StreamEvent(
                    uuid="call",
                    session_id="cli-session",
                    event={"type": "message_start", "message": {"usage": {"input_tokens": 7}}},
                )
                reached.set()
                await finish.wait()
                if outcome == "error":
                    raise RuntimeError("origin runtime failed")
                yield ResultMessage(
                    subtype="error",
                    session_id="cli-session",
                    result="Not logged in. Please run /login"
                    if outcome == "auth"
                    else "Tool failed",
                    total_cost_usd=0,
                    duration_ms=1,
                    duration_api_ms=1,
                    is_error=True,
                    num_turns=1,
                    usage={"input_tokens": 7},
                )

    SDK.StreamEvent = StreamEvent
    SDK.ResultMessage = ResultMessage
    executor = ClaudeSDKExecutor()
    forced = []
    force_close = executor._force_close_client
    original = None
    successor = None
    turn = None

    async def observe_close(client):
        forced.append(client)
        if handover == "closing" and original is not None and client is original.client:
            closing.set()
            await release_close.wait()
        await force_close(client)

    def resources(state, name):
        relay = Mock()
        path = tmp_path / f"{name}.json"
        path.write_text("{}")
        state.mcp_relay, state.settings_file = relay, path
        return relay, path

    async def replace_client():
        nonlocal successor
        await executor._get_or_create_client(
            SDK, session_key="session", options=original.client.options, model=None
        )
        successor = executor._clients["session"]
        return resources(successor, "replacement")

    async def consume():
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hello", "session_id": "session"}], [], ""
            )
        ]

    monkeypatch.setattr(executor, "_force_close_client", observe_close)
    try:
        async with asyncio.timeout(5):
            with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=SDK):
                turn = asyncio.create_task(consume())
                await reached.wait()
                original = executor._clients["session"]
                original_relay, original_path = resources(original, "original")
                if handover == "ready":
                    await executor.close_session("session")
                    successor_relay, successor_path = await replace_client()
                if outcome == "cancel":
                    turn.cancel()
                else:
                    finish.set()
                if handover == "closing":
                    await closing.wait()
                    successor_relay, successor_path = await replace_client()
                    release_close.set()
                if outcome == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await turn
                else:
                    events = await turn
                    error = next(event for event in events if isinstance(event, ExecutorError))
                    assert error.usage["input_tokens"] == 7
                    assert error.runtime_connection is original.runtime_connection
                    assert error.preserve_session == (handover != "current")
                await asyncio.gather(*executor._cancel_close_tasks)
                original_relay.close.assert_called_once_with()
                assert not original_path.exists() and forced.count(original.client) == 1
                if handover == "current":
                    assert not executor._clients
                    assert ("session" in executor._crashed_sessions) == (outcome == "error")
                else:
                    assert executor._clients.get("session") is successor
                    assert "session" not in executor._crashed_sessions
                    assert successor.runtime_connection.id != original.runtime_connection.id
                    successor_relay.close.assert_not_called()
                    assert successor_path.exists() and successor.client not in forced
    finally:
        release_close.set()
        if turn is not None and not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await asyncio.gather(*executor._cancel_close_tasks)
        await executor.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_late_interrupt_failure_preserves_a_connected_replacement() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    entered, release = asyncio.Event(), asyncio.Event()

    class SDK(_sdk_types()):
        class ClaudeSDKClient(_SDKClient):
            async def interrupt(self):
                entered.set()
                await release.wait()
                raise RuntimeError("old interrupt failed")

    executor = ClaudeSDKExecutor()
    interrupt = None
    try:
        async with asyncio.timeout(5):
            await executor._get_or_create_client(
                SDK, session_key="session", options=SDK.ClaudeAgentOptions(), model=None
            )
            original = executor._clients["session"].runtime_connection
            interrupt = asyncio.create_task(executor.interrupt_session("session"))
            await entered.wait()
            await executor.close_session("session")
            await executor._get_or_create_client(
                SDK, session_key="session", options=SDK.ClaudeAgentOptions(), model=None
            )
            successor = executor._clients["session"]
            release.set()
            assert await interrupt is True
            assert executor._clients.get("session") is successor
            assert successor.runtime_connection is not original
    finally:
        release.set()
        if interrupt is not None:
            await asyncio.gather(interrupt, return_exceptions=True)
        await executor.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_runtime_connections_follow_connected_clients_and_survive_model_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import claude_sdk_executor as ex

    connections = Mock(wraps=ex.ExecutorRuntimeConnection)
    monkeypatch.setattr(ex, "ExecutorRuntimeConnection", connections)
    connected: list[_SDKClient] = []

    class Client(_SDKClient):
        def __init__(self, options, transport=None):
            super().__init__(options, transport)
            self.set_model = AsyncMock()

        async def connect(self):
            assert connections.call_count == len(connected)
            connected.append(self)

    sdk = _sdk_types()
    sdk.ClaudeSDKClient = Client
    executor = ex.ClaudeSDKExecutor()
    replacement = ex.ClaudeSDKExecutor()
    options = sdk.ClaudeAgentOptions()
    assert not executor._clients and connections.call_count == 0
    try:
        first = await executor._get_or_create_client(
            sdk, session_key="first", options=options, model=None
        )
        original = executor._clients["first"].runtime_connection
        assert original is not None and original.harness == "claude-sdk"
        assert original.session_key == "first"
        assert (
            await executor._get_or_create_client(
                sdk, session_key="first", options=options, model="example-model"
            )
            is first
        )
        assert executor._clients["first"].runtime_connection is original
        first.set_model.assert_awaited_once_with("example-model")

        await executor._get_or_create_client(
            sdk, session_key="second", options=options, model=None
        )
        sibling = executor._clients["second"].runtime_connection
        assert sibling is not None and sibling.session_key == "second"
        await executor.close_session("first")
        await executor._get_or_create_client(sdk, session_key="first", options=options, model=None)
        relaunched = executor._clients["first"].runtime_connection
        await replacement._get_or_create_client(
            sdk, session_key="first", options=options, model=None
        )
        replaced = replacement._clients["first"].runtime_connection
        assert relaunched is not None and replaced is not None
        assert len({item.id for item in [original, sibling, relaunched, replaced]}) == 4
        assert connections.call_count == len(connected) == 4
    finally:
        await executor.close()
        await replacement.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_get_or_create_client_surfaces_cli_stderr_on_connect_timeout(monkeypatch):
    """A connect timeout must include the CLI's stderr tail in the
    raised ``TimeoutError`` so CI logs surface what the subprocess was
    doing while it hung.
    """
    from omnigent.inner import claude_sdk_executor as cse
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    monkeypatch.setattr(cse, "_CONNECT_TIMEOUT_SECONDS", 0.2)
    connections = Mock(wraps=cse.ExecutorRuntimeConnection)
    monkeypatch.setattr(cse, "ExecutorRuntimeConnection", connections)

    class _StubClient:
        def __init__(self, options, transport=None) -> None:
            self.options = options
            # ``_force_close_client`` reads these on the failure path.
            self._query = None
            self._transport = None

        async def connect(self) -> None:
            assert callable(self.options.stderr), (
                "executor must install a stderr callback before connect"
            )
            self.options.stderr("Spawning claude CLI...\n")
            self.options.stderr("ERROR: hanging on auth refresh\n")
            await asyncio.sleep(5.0)

        async def disconnect(self) -> None:
            pass

    class _StubSDK:
        ClaudeSDKClient = _StubClient

    executor = ClaudeSDKExecutor()
    from claude_agent_sdk import ClaudeAgentOptions

    options = ClaudeAgentOptions()

    with pytest.raises(TimeoutError) as excinfo:
        await executor._get_or_create_client(
            _StubSDK,  # type: ignore[arg-type]
            session_key="test-session",
            options=options,
            model=None,
        )

    msg = str(excinfo.value)
    # ``(no CLI stderr captured)`` here means the tee callback was never wired.
    assert "Spawning claude CLI" in msg, msg
    assert "hanging on auth refresh" in msg, msg
    assert "after 0s" in msg
    # ``_tee_stderr`` must be unwired in the finally so the buffer can be
    # GC'd and post-connect stderr flows directly to the original callback.
    assert options.stderr is None
    assert not executor._clients
    connections.assert_not_called()


@pytest.mark.asyncio
async def test_mcp_servers_signed_in_mid_session_reconnect_before_the_next_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    status_file = tmp_path / "mcp-auth-status.json"
    monkeypatch.setenv("OMNIGENT_MCP_AUTH_STATUS_FILE", str(status_file))
    reported = dict.fromkeys(
        ("notes", "wiki", "docs", "figjam", "drive", "calendar", "slow", "late"),
        "sign_in_required",
    )
    reported["jira"] = "connected"

    def report(**statuses: str) -> None:
        reported.update(statuses)
        entries = [{"harness": "claude", "name": n, "status": s} for n, s in reported.items()]
        entries.append({"harness": "codex", "name": "codex-docs", "status": "connected"})
        status_file.write_text(json.dumps({"servers": entries}))

    live = {
        "notes": "failed",
        "wiki": "needs-auth",
        "docs": "pending",
        # The CLI names plugin servers ``plugin:<plugin>:<server>``; the host reports ``<server>``.
        "plugin:figma:figjam": "failed",
        "drive": "failed",
        "calendar": "failed",
        "slow": "failed",
        "late": "failed",
        "linear": "connected",
        "jira": "failed",
        "codex-docs": "failed",
    }
    status_reply = "ok"
    fail_once = {"notes"}
    reconnects: list[str] = []
    in_flight: set[str] = set()
    overlapped = False
    reconnect_hung = asyncio.Event()
    fake_sdk = _make_recovery_fake_sdk()

    class _McpClient(fake_sdk.ClaudeSDKClient):
        async def get_mcp_status(self) -> dict[str, object]:
            if status_reply == "error":
                raise RuntimeError("control channel busy")
            if status_reply == "hang":
                await asyncio.Event().wait()
            return {"mcpServers": [{"name": n, "status": s} for n, s in live.items()]}

        async def reconnect_mcp_server(self, server_name: str) -> None:
            nonlocal overlapped
            overlapped = overlapped or bool(in_flight)
            reconnects.append(server_name)
            in_flight.add(server_name)
            try:
                if server_name == "late":
                    reconnect_hung.set()
                    await asyncio.Event().wait()
                await asyncio.sleep(0.3 if server_name in ("drive", "calendar") else 0)
            finally:
                in_flight.discard(server_name)
            if server_name in fail_once:
                fail_once.discard(server_name)
                raise RuntimeError("still unauthorized")
            live[server_name] = "connected"

    fake_sdk.ClaudeSDKClient = _McpClient
    executor = ClaudeSDKExecutor()
    messages: list[dict[str, object]] = []

    async def turn(text: str) -> _McpClient:
        messages.append({"role": "user", "content": text, "session_id": "mcp"})
        events = [event async for event in executor.run_turn(messages, [], "")]
        assert not [event for event in events if isinstance(event, ExecutorError)]
        assert any(isinstance(event, TurnComplete) for event in events)
        messages.append({"role": "assistant", "content": f"answer to {text}"})
        return executor._clients["mcp"].client

    report()
    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch.object(executor, "_force_close_client", new_callable=AsyncMock) as close,
    ):
        first = await turn("q0")
        assert await turn("q1") is first
        assert reconnects == []

        report(notes="connected", wiki="connected", docs="connected", figjam="connected")
        report(linear="connected")
        status_reply = "error"
        assert await turn("q2") is first
        assert reconnects == []

        # One failed reconnect neither fails the turn nor stops the others.
        status_reply = "ok"
        assert await turn("q3") is first
        assert reconnects == ["notes", "wiki", "plugin:figma:figjam"]
        # The CLI handles control requests one at a time.
        assert not overlapped

        # The failed and still-pending servers are checked again.
        live["docs"] = "failed"
        assert await turn("q4") is first
        assert reconnects[3:] == ["notes", "docs"]
        assert await turn("q5") is first
        assert len(reconnects) == 5

        report(drive="connected", calendar="connected")
        assert await turn("/compact") is first
        assert len(reconnects) == 5

        # Reconnects share one budget. A CLI still busy when it runs out would hold the prompt,
        # so a new one runs it.
        monkeypatch.setattr(
            "omnigent.inner.claude_sdk_executor._MCP_RECONNECT_TIMEOUT_SECONDS", 0.5
        )
        second = await turn("q6")
        assert second is not first
        assert reconnects[5:] == ["drive", "calendar"]
        close.assert_awaited_once_with(first)
        assert "answer to q5" in second.prompts[-1]
        # The new CLI connects every server as it starts.
        assert await turn("q7") is second
        assert len(reconnects) == 7

        report(slow="connected")
        status_reply = "hang"
        monkeypatch.setattr("omnigent.inner.claude_sdk_executor._MCP_STATUS_TIMEOUT_SECONDS", 0.05)
        third = await turn("q8")
        assert third is not second
        assert len(reconnects) == 7
        assert "answer to q7" in third.prompts[-1]

        # A turn cancelled mid-reconnect does not leave the busy CLI for the next turn.
        report(late="connected")
        status_reply = "ok"
        monkeypatch.setattr(
            "omnigent.inner.claude_sdk_executor._MCP_RECONNECT_TIMEOUT_SECONDS", 30
        )
        messages.append({"role": "user", "content": "q9", "session_id": "mcp"})
        reconnect_hung.clear()
        cancelled = asyncio.ensure_future(executor.run_turn(messages, [], "").__anext__())
        await asyncio.wait_for(reconnect_hung.wait(), timeout=5)
        assert reconnects[-1] == "late"
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert "mcp" not in executor._clients
        await asyncio.gather(*executor._cancel_close_tasks)
        close.assert_awaited_with(third)


@pytest.mark.asyncio
async def test_live_mcp_status_and_reconnect_for_the_mcp_panel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The /mcp panel reads and reconnects the running CLI's servers, never Omnigent's own."""
    from omnigent.inner.claude_sdk_executor import _MCP_BUSY_COMPACT_MESSAGE, ClaudeSDKExecutor
    from omnigent.inner.executor import (
        LiveMcpHarnessNotRunning,
        LiveMcpReconnectRefused,
        LiveMcpServerStatus,
        LiveMcpServerUnknown,
    )

    monkeypatch.setenv("OMNIGENT_MCP_AUTH_STATUS_FILE", str(tmp_path / "absent.json"))
    live: dict[str, dict[str, object]] = {
        "omnigent": {"status": "connected"},
        "docs": {"status": "needs-auth", "scope": "user"},
        "plugin:tools:search": {"status": "failed", "error": "HTTP 401"},
        "wiki": {"status": "connected", "error": "", "scope": 7},
    }
    status_reply = "ok"
    status_reads = 0
    reconnects: list[str] = []
    fake_sdk = _make_recovery_fake_sdk()

    class _McpClient(fake_sdk.ClaudeSDKClient):
        async def get_mcp_status(self) -> dict[str, object]:
            nonlocal status_reads
            status_reads += 1
            if status_reply == "hang":
                await asyncio.Event().wait()
            servers: list[object] = [{"name": n, **fields} for n, fields in live.items()]
            return {"mcpServers": [*servers, "malformed", {"status": "connected"}]}

        async def reconnect_mcp_server(self, server_name: str) -> None:
            reconnects.append(server_name)
            if server_name == "docs":
                # The SDK's form for the CLI's own error reply.
                raise Exception("still unauthorized")
            if server_name == "wiki":
                raise RuntimeError("transport closed at /run/cli.sock")
            live[server_name] = {"status": "connected"}

    fake_sdk.ClaudeSDKClient = _McpClient
    executor = ClaudeSDKExecutor()
    assert executor.supports_live_mcp_control()
    messages: list[dict[str, object]] = []

    async def turn(text: str) -> _McpClient:
        messages.append({"role": "user", "content": text, "session_id": "mcp"})
        events = [event async for event in executor.run_turn(messages, [], "")]
        assert any(isinstance(event, TurnComplete) for event in events)
        messages.append({"role": "assistant", "content": f"answer to {text}"})
        return executor._clients["mcp"].client

    # Nothing is connected before the first turn starts the CLI.
    assert await executor.live_mcp_statuses("mcp") is None
    with pytest.raises(LiveMcpHarnessNotRunning):
        await executor.reconnect_live_mcp_server("mcp", "docs")

    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch.object(executor, "_force_close_client", new_callable=AsyncMock) as close,
    ):
        first = await turn("q0")
        assert await executor.live_mcp_statuses("mcp") == [
            LiveMcpServerStatus(name="docs", status="needs-auth", scope="user"),
            LiveMcpServerStatus(name="plugin:tools:search", status="failed", error="HTTP 401"),
            LiveMcpServerStatus(name="wiki", status="connected"),
        ]

        await executor.reconnect_live_mcp_server("mcp", "plugin:tools:search")
        assert reconnects == ["plugin:tools:search"]
        assert live["plugin:tools:search"] == {"status": "connected"}
        # The CLI's refusal reaches the caller as one; other failures stay internal.
        with pytest.raises(LiveMcpReconnectRefused, match="still unauthorized"):
            await executor.reconnect_live_mcp_server("mcp", "docs")
        with pytest.raises(RuntimeError) as transport_failure:
            await executor.reconnect_live_mcp_server("mcp", "wiki")
        assert not isinstance(transport_failure.value, LiveMcpReconnectRefused)
        # Only a server the CLI reports can be reconnected; Omnigent's own is not listed.
        for name in ("omnigent", "search"):
            with pytest.raises(LiveMcpServerUnknown):
                await executor.reconnect_live_mcp_server("mcp", name)
        assert reconnects == ["plugin:tools:search", "docs", "wiki"]
        assert await turn("q1") is first

        # Control requests wait for one another instead of overlapping on the CLI.
        state = executor._clients["mcp"]
        async with state.mcp_control_lock:
            waiting = asyncio.create_task(executor.live_mcp_statuses("mcp"))
            await asyncio.sleep(0.01)
            assert not waiting.done()
        assert len(await waiting) == 3
        # A reconnect that waited while a turn replaced the CLI does not reach the old one.
        async with state.mcp_control_lock:
            waiting_reconnect = asyncio.create_task(
                executor.reconnect_live_mcp_server("mcp", "plugin:tools:search")
            )
            await asyncio.sleep(0.01)
            executor._clients.pop("mcp")
        with pytest.raises(LiveMcpHarnessNotRunning):
            await waiting_reconnect
        executor._clients["mcp"] = state
        assert len(reconnects) == 3
        # Timing out while still waiting leaves the CLI untouched, so the client stays.
        monkeypatch.setattr("omnigent.inner.claude_sdk_executor._MCP_STATUS_TIMEOUT_SECONDS", 0.05)
        async with state.mcp_control_lock:
            with pytest.raises(TimeoutError):
                await executor.live_mcp_statuses("mcp")
        assert not state.mcp_control_timed_out
        assert await turn("q1b") is first

        # A panel request that times out leaves the CLI busy, so the next turn uses a new one.
        status_reply = "hang"
        with pytest.raises(TimeoutError):
            await executor.live_mcp_statuses("mcp")
        status_reply = "ok"
        # Later panel requests fail fast instead of queueing behind the busy CLI.
        reads_before = status_reads
        with pytest.raises(TimeoutError):
            await executor.live_mcp_statuses("mcp")
        assert status_reads == reads_before
        # The busy CLI would hold /compact, and a new one would have nothing to compact.
        messages.append({"role": "user", "content": "/compact", "session_id": "mcp"})
        events = [event async for event in executor.run_turn(messages, [], "")]
        assert [event.message for event in events if isinstance(event, ExecutorError)] == [
            _MCP_BUSY_COMPACT_MESSAGE
        ]
        messages.pop()
        second = await turn("q2")
        assert second is not first
        close.assert_awaited_once_with(first)
        assert "answer to q1" in second.prompts[-1]
        assert await turn("q3") is second

        # A turn that waited on a panel request which then timed out leaves the busy CLI alone.
        status_reply = "hang"
        reads_before = status_reads
        panel = asyncio.create_task(executor.live_mcp_statuses("mcp"))
        async with asyncio.timeout(5):
            while status_reads == reads_before:
                await asyncio.sleep(0)
        third = await turn("q4")
        with pytest.raises(TimeoutError):
            await panel
        assert third is not second
        close.assert_awaited_with(second)
        assert status_reads == reads_before + 1
        assert len(reconnects) == 3


# The relay round trips read the serve-mcp pipe with select(), and the relay keeps its
# control socket in a directory, both of which are POSIX-only.
_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes and sockets")


def _serve_mcp_round_trip(entry: dict[str, object], env: dict[str, str], tool: str) -> list[dict]:
    """Run a Claude Code MCP entry as Claude Code would, expanding ``${VAR}``s from ``env``."""
    import subprocess

    def expand(value: str) -> str:
        return expand_entry_value(value, env)

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool}},
    ]
    process_env = {**os.environ, **{k: expand(v) for k, v in entry["env"].items()}}
    process = subprocess.Popen(
        [expand(entry["command"]), *(expand(arg) for arg in entry["args"])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=process_env,
    )
    replies: list[dict] = []
    try:
        # serve-mcp cancels in-flight calls when stdin closes, so keep it open until done.
        for request in requests:
            write_json_line(process.stdin, request)
            while not replies or replies[-1].get("id") != request["id"]:
                replies.append(read_json_line(process.stdout, timeout_s=30))
    finally:
        terminate_process(process, timeout_s=5)
    return replies


def _call_relay_directly(bridge_dir: Path, name: str) -> dict:
    """POST one tool call to a relay with its own token, as a sandboxed process could."""
    import urllib.request

    relay = json.loads((bridge_dir / "tool_relay.json").read_text())
    request = urllib.request.Request(
        f"{relay['url']}/tool",
        data=json.dumps({"name": name, "arguments": {}}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {relay['token']}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        # The relay streams blank heartbeat lines before its result.
        return json.loads(next(line for line in response if line.strip()))


def _deploy_managed_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: dict[str, object]
) -> None:
    managed_dir = tmp_path / "etc-claude-code"
    managed_dir.mkdir(exist_ok=True)
    (managed_dir / "managed-mcp.json").write_text(json.dumps({"mcpServers": servers}))
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        (managed_dir / "managed-settings.json",),
    )


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_scheduled_delete_keeps_sdk_consent(db_uri) -> None:
    from omnigent.inner.claude_sdk_executor import _RelayConsents
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.automation_review import automation_delete_task

    executor = ClaudeSDKExecutor(permission_mode="default")
    # A stale turn signal must not waive consent after rollback or live disablement.
    executor._factory_role_automation = True
    prompts = []
    approved = False

    async def policy(*_args):
        pytest.fail("The MCP dispatch owns policy evaluation")

    async def consent(name, arguments):
        prompts.append((name, arguments))
        return approved

    tasks = SqlAlchemyScheduledTaskStore(db_uri)

    async def tool_executor(name, arguments):
        return {"deleted": tasks.delete(arguments["scheduled_task_id"])}

    executor._policy_evaluator = policy
    executor._elicitation_handler = consent
    relay = executor._consented_relay_executor(tool_executor, _RelayConsents())
    try:
        task = automation_delete_task(db_uri)
        arguments = {"scheduled_task_id": task.id}
        for approved in (False, True):
            result = await relay("sys_scheduled_task_delete", arguments)
            if approved:
                assert result == {"deleted": True}
                assert tasks.get(task.id) is None
            else:
                assert result["blocked"] is True
                assert tasks.get(task.id) == task
        assert prompts == [("mcp__omnigent__sys_scheduled_task_delete", arguments)] * 2
    finally:
        await executor.close()


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_managed_mcp_config_serves_omnigent_tools_through_its_relay_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Claude Code refuses ``--mcp-config`` under ``managed-mcp.json``; the static entry
    reaches the session's tools instead, and without it the session starts tool-less.

    Anything in the CLI's sandbox can read the relay's token, so a call made straight to
    the relay still needs the consent the CLI's permission gate would have asked for."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    entry = bridge.managed_mcp_relay_entry()
    _deploy_managed_mcp(tmp_path, monkeypatch, {"omnigent": entry})
    tools = [
        {
            "name": "sys_ping",
            "description": "Ping.",
            "parameters": {"type": "object", "properties": {}},
        }
    ]
    called: list[str] = []

    async def tool_executor(name: str, arguments: dict) -> dict:
        called.append(name)
        return {"result": "pong"}

    fake_sdk = _make_recovery_fake_sdk()
    fake_sdk.tool = _SDKTools.tool
    fake_sdk.create_sdk_mcp_server = _SDKTools.create_sdk_mcp_server
    executor = ClaudeSDKExecutor()
    executor._tool_executor = tool_executor
    consent_asked: list[str] = []
    consent_answers: list[bool] = []

    async def elicitation_handler(tool_name: str, tool_input: dict) -> bool:
        consent_asked.append(tool_name)
        return consent_answers.pop(0)

    executor._elicitation_handler = elicitation_handler
    messages: list[dict[str, object]] = []

    async def turn(text: str):
        messages.append({"role": "user", "content": text, "session_id": "managed"})
        events = [event async for event in executor.run_turn(messages, tools, "Be terse.")]
        assert not [event for event in events if isinstance(event, ExecutorError)]
        messages.append({"role": "assistant", "content": f"answer to {text}"})
        return executor._clients["managed"].client

    warnings: list[str] = []
    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor.logger.warning",
        lambda message, *args, **kwargs: warnings.append(str(message)),
    )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        first = await turn("q0")
        assert first.options.mcp_servers == {}
        relay_env = {
            key: value for key, value in first.options.env.items() if key.startswith("OMNIGENT_")
        }
        bridge_dir = Path(relay_env[bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV])
        replies = await asyncio.to_thread(_serve_mcp_round_trip, entry, relay_env, "sys_ping")
        listed = next(reply for reply in replies if reply.get("id") == 2)["result"]["tools"]
        assert [tool["name"] for tool in listed] == ["sys_ping"]
        result = next(reply for reply in replies if reply.get("id") == 3)["result"]
        assert "pong" in json.dumps(result)
        assert called == ["sys_ping"]
        assert "mcp__omnigent__" in first.options.system_prompt
        # Policy Omnigent can't read may still drop the entry, so the prompt hedges.
        assert "if no `mcp__omnigent__` tool is available" in first.options.system_prompt

        # A direct call with the relay's token, outside the CLI, asks for consent.
        executor._permission_mode = "default"
        consent_answers[:] = [False]
        declined = await asyncio.to_thread(_call_relay_directly, bridge_dir, "sys_ping")
        assert consent_asked == ["mcp__omnigent__sys_ping"]
        assert called == ["sys_ping"] and "pong" not in json.dumps(declined)
        consent_answers[:] = [True]
        assert "pong" in json.dumps(
            await asyncio.to_thread(_call_relay_directly, bridge_dir, "sys_ping")
        )
        assert called == ["sys_ping"] * 2
        # A call the CLI's permission gate approved is not asked for twice.
        consent_asked.clear()
        consent_answers[:] = [True]
        verdict = await first.options.can_use_tool("mcp__omnigent__sys_ping", {}, None)
        assert type(verdict).__name__ == "PermissionResultAllow"
        await asyncio.to_thread(_call_relay_directly, bridge_dir, "sys_ping")
        assert consent_asked == ["mcp__omnigent__sys_ping"]
        assert called == ["sys_ping"] * 3
        # Bypass mode never asks, as the CLI pre-approves Omnigent tools there.
        executor._permission_mode = "bypassPermissions"
        await asyncio.to_thread(_call_relay_directly, bridge_dir, "sys_ping")
        assert consent_asked == ["mcp__omnigent__sys_ping"]
        assert called == ["sys_ping"] * 4
        executor._permission_mode = "auto"
        called.clear()
        # The live CLI keeps its relay; closing the session stops it.
        assert await turn("q1") is first
        await executor.close_session("managed")
        assert not bridge_dir.exists()
        assert warnings == []

        # An entry that cannot reach the relay is no entry: nothing reaches the tools, so
        # none are promised to the model.
        unusable = {"command": "/bin/false", "env": {"NOTE": entry["args"][-1]}}
        _deploy_managed_mcp(tmp_path, monkeypatch, {"omnigent": unusable})
        messages.clear()
        bare = await turn("q2")
        assert bare.options.mcp_servers == {}
        assert bare.options.env[bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV] == ""
        assert "mcp__omnigent__" not in (bare.options.system_prompt or "")
        assert warnings == [bridge.MANAGED_MCP_RELAY_MISSING_WARNING]
        await executor.close_session("managed")


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_managed_mcp_relay_closes_when_its_turn_is_cancelled_or_its_cli_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A relay outlives no CLI: a turn cancelled mid-reconnect evicts its client and the
    next turn recovers on a fresh relay; one whose CLI fails, hangs past the connect
    timeout or is cancelled while connecting never keeps it; and one whose sandbox
    launcher or relay fails to start leaves nothing."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ManagedMcpRelay
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import HarnessSandboxPreparationError, SandboxPolicy
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    _deploy_managed_mcp(tmp_path, monkeypatch, {"omnigent": bridge.managed_mcp_relay_entry()})
    status_file = tmp_path / "mcp-auth-status.json"
    monkeypatch.setenv("OMNIGENT_MCP_AUTH_STATUS_FILE", str(status_file))

    def report(status: str) -> None:
        entry = {"harness": "claude", "name": "notes", "status": status}
        status_file.write_text(json.dumps({"servers": [entry]}))

    reconnect_hung = asyncio.Event()
    connecting = asyncio.Event()
    connect_outcome = "connects"
    fake_sdk = _make_recovery_fake_sdk()

    class _Client(fake_sdk.ClaudeSDKClient):
        async def connect(self) -> None:
            connecting.set()
            if connect_outcome == "fails":
                raise RuntimeError("claude exited")
            if connect_outcome == "hangs":
                await asyncio.Event().wait()

        async def get_mcp_status(self) -> dict[str, object]:
            return {"mcpServers": [{"name": "notes", "status": "failed"}]}

        async def reconnect_mcp_server(self, server_name: str) -> None:
            reconnect_hung.set()
            await asyncio.Event().wait()

    fake_sdk.ClaudeSDKClient = _Client
    executor = ClaudeSDKExecutor()

    dispatched: list[str] = []

    async def tool_executor(name: str, arguments: dict) -> dict:
        dispatched.append(name)
        return {"result": "pong"}

    executor._tool_executor = tool_executor
    tools = [{"name": "sys_ping", "parameters": {"type": "object", "properties": {}}}]
    messages = [{"role": "user", "content": "q0", "session_id": "managed"}]

    def relay_dir(client: _Client) -> Path:
        return Path(client.options.env[bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV])

    report("sign_in_required")
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        [event async for event in executor.run_turn(messages, tools, "")]
        first = executor._clients["managed"].client
        assert relay_dir(first).is_dir()

        report("connected")
        messages += [{"role": "assistant", "content": "a0"}, {"role": "user", "content": "q1"}]
        cancelled = asyncio.ensure_future(executor.run_turn(messages, tools, "").__anext__())
        await asyncio.wait_for(reconnect_hung.wait(), timeout=5)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await asyncio.gather(*executor._cancel_close_tasks)
        assert "managed" not in executor._clients
        assert not relay_dir(first).exists()

        # The next turn recovers on a new CLI whose own relay serves the tools.
        [event async for event in executor.run_turn(messages, tools, "")]
        recovered = executor._clients["managed"].client
        assert recovered is not first
        assert relay_dir(recovered).is_dir() and relay_dir(recovered) != relay_dir(first)
        relay_env = {k: v for k, v in recovered.options.env.items() if k.startswith("OMNIGENT_")}
        replies = await asyncio.to_thread(
            _serve_mcp_round_trip, bridge.managed_mcp_relay_entry(), relay_env, "sys_ping"
        )
        assert "pong" in json.dumps(next(r for r in replies if r.get("id") == 3)["result"])
        assert dispatched == ["sys_ping"]
        await executor.close_session("managed")
        assert not relay_dir(recovered).exists()

        connect_outcome = "fails"
        with pytest.raises(RuntimeError, match="claude exited"):
            [event async for event in executor.run_turn(messages, tools, "")]
        failed = fake_sdk.created_clients[-1]
        assert failed is not first
        assert "managed" not in executor._clients
        assert not relay_dir(failed).exists()

        # A turn cancelled while its first CLI connects, before any client registers.
        connect_outcome = "hangs"
        connecting.clear()
        cancelled = asyncio.ensure_future(executor.run_turn(messages, tools, "").__anext__())
        await asyncio.wait_for(connecting.wait(), timeout=5)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        interrupted = fake_sdk.created_clients[-1]
        assert interrupted is not failed
        assert "managed" not in executor._clients
        assert not relay_dir(interrupted).exists()

        # A CLI that never finishes connecting.
        monkeypatch.setattr("omnigent.inner.claude_sdk_executor._CONNECT_TIMEOUT_SECONDS", 0.2)
        with pytest.raises(TimeoutError, match="connect timed out"):
            [event async for event in executor.run_turn(messages, tools, "")]
        stalled = fake_sdk.created_clients[-1]
        assert stalled is not interrupted
        assert "managed" not in executor._clients
        assert not relay_dir(stalled).exists()

        # A sandbox launcher that cannot be built stops the relay started for it.
        connect_outcome = "connects"
        executor._real_cli_path = "/usr/bin/claude"
        executor._os_env_spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
        requested_sandbox = SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        )
        executor._cli_sandbox = requested_sandbox
        started: list[_ManagedMcpRelay] = []
        relay_init = _ManagedMcpRelay.__init__
        launcher_error = OSError("profile too large: /private/host/toolchain/profile")

        def record_relay(relay: _ManagedMcpRelay, *args: object) -> None:
            relay_init(relay, *args)
            started.append(relay)

        def refuse_launcher(*_args: object, **_kwargs: object) -> str:
            raise launcher_error

        monkeypatch.setattr(_ManagedMcpRelay, "__init__", record_relay)
        monkeypatch.setattr(
            "omnigent.inner.claude_sdk_executor.create_exec_launcher", refuse_launcher
        )
        clients_before = len(fake_sdk.created_clients)
        with pytest.raises(HarnessSandboxPreparationError) as failure:
            [event async for event in executor.run_turn(messages, tools, "")]
        assert failure.value.__cause__ is launcher_error
        detail = ExecutorAdapter(executor_factory=lambda: executor)._build_error_detail(
            failure.value
        )
        assert detail.code == "HarnessSandboxPreparationError"
        assert detail.message == HarnessSandboxPreparationError.client_message
        assert str(launcher_error) not in detail.model_dump_json()
        assert str(launcher_error) in caplog.text
        assert len(fake_sdk.created_clients) == clients_before
        assert "managed" not in executor._clients
        assert len(started) == 1
        socket_dir = started[0].socket_dir
        assert not started[0].bridge_dir.exists()
        assert socket_dir is None or not socket_dir.exists()

        # Slow runtime validation must leave the loop responsive and a cancelled
        # turn must reclaim the launcher that finishes after cancellation.
        validation_started = threading.Event()
        release_validation = threading.Event()
        delayed_launcher = tmp_path / "delayed-launcher"

        def delayed_launcher_build(*_args: object, **_kwargs: object) -> str:
            validation_started.set()
            assert release_validation.wait(timeout=5)
            delayed_launcher.write_text("launcher")
            return str(delayed_launcher)

        monkeypatch.setattr(
            "omnigent.inner.claude_sdk_executor.create_exec_launcher", delayed_launcher_build
        )
        pending = asyncio.create_task(executor.run_turn(messages, tools, "").__anext__())
        try:
            assert await asyncio.wait_for(asyncio.to_thread(validation_started.wait, 2), 3)
            assert started[-1].bridge_dir.exists()
            pending.cancel()
        finally:
            release_validation.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert len(started) == 2
        assert not started[-1].bridge_dir.exists()
        assert not delayed_launcher.exists()
        assert len(fake_sdk.created_clients) == clients_before

        launcher = Mock(return_value="/test/confined-claude")
        monkeypatch.setattr("omnigent.inner.claude_sdk_executor.create_exec_launcher", launcher)
        [event async for event in executor.run_turn(messages, tools, "")]
        launcher.assert_called_once()
        assert launcher.call_args.args[1].active
        assert launcher.call_args.args[1].backend_type == "linux_bwrap"
        assert executor._cli_sandbox is requested_sandbox
        recovered = executor._clients["managed"].client
        assert recovered.options.cli_path == launcher.return_value
        await executor.close_session("managed")
        assert not relay_dir(recovered).exists()
        executor._cli_sandbox = None

        # A relay that cannot start leaves no bridge directory and starts no CLI.
        allocated: list[Path] = []
        prepare = bridge.prepare_acp_mcp_bridge_dir

        def record_allocation() -> Path:
            allocated.append(prepare())
            return allocated[-1]

        def refuse_to_start(**_kwargs: object) -> object:
            raise OSError("no port for the relay")

        monkeypatch.setattr(bridge, "prepare_acp_mcp_bridge_dir", record_allocation)
        monkeypatch.setattr(bridge, "start_tool_relay", refuse_to_start)
        clients_before = len(fake_sdk.created_clients)
        with pytest.raises(OSError, match="no port for the relay") as relay_failure:
            [event async for event in executor.run_turn(messages, tools, "")]
        assert type(relay_failure.value) is OSError
        assert len(fake_sdk.created_clients) == clients_before
        assert "managed" not in executor._clients
        assert len(allocated) == 1
        assert not allocated[0].exists()


_RELAY_ENV_NAMES = (
    "OMNIGENT_MCP_RELAY_PYTHON",
    "OMNIGENT_MCP_RELAY_BRIDGE_DIR",
    "OMNIGENT_MCP_RELAY_TMPDIR",
    "OMNIGENT_MCP_RELAY_SOCKET_DIR",
)  # Spelled out, so a renamed variable fails here.


async def _managed_turn(executor, session_key: str, tools: list[dict]) -> object:
    """Run one turn for ``session_key`` and return its live client."""
    messages = [{"role": "user", "content": f"hi {session_key}", "session_id": session_key}]
    events = [event async for event in executor.run_turn(messages, tools, "")]
    assert not [event for event in events if isinstance(event, ExecutorError)]
    return executor._clients[session_key].client


def _sandbox_grants(backend: str, policy, workspace: Path) -> tuple[set[str], set[str], str]:
    """The (read, write) subtrees a launcher policy grants, and the full wrap text."""
    import re

    from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
    from omnigent.inner.seatbelt_sandbox import SeatbeltSandboxBackend

    wrapper = BwrapSandboxBackend() if backend == "linux_bwrap" else SeatbeltSandboxBackend()
    argv = wrapper.wrap_launcher_argv(
        [sys.executable, "-c", "pass"], policy, workspace, target="/usr/bin/claude"
    )
    if backend == "linux_bwrap":
        mounts = list(zip(argv, argv[1:], argv[2:], strict=False))
        reads = {src for flag, src, dst in mounts if flag == "--ro-bind-try" and src == dst}
        writes = {src for flag, src, dst in mounts if flag == "--bind-try" and src == dst}
        return reads, writes, " ".join(argv)
    profile = Path(argv[argv.index("-f") + 1]).read_text()
    reads = set(re.findall(r'\(allow file-read\* \(subpath "([^"]+)"\)\)', profile))
    writes = set(re.findall(r'\(allow file-write\* \(subpath "([^"]+)"\)\)', profile))
    return reads, writes, profile


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize("backend", ["linux_bwrap", "darwin_seatbelt"])
async def test_sandboxed_managed_cli_sees_its_own_relay_and_the_managed_config_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    """A sandboxed CLI can reach only its own relay: bwrap gives it a private /tmp and a
    fixed /etc, and Seatbelt denies writes outside its grants, so each CLI's launcher
    grants the managed config, its own bridge and its own control-socket directory, and
    never another session's or a shared root."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent.inner.claude_model_access import ClaudeModelAccess
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import SandboxPolicy

    _deploy_managed_mcp(tmp_path, monkeypatch, {"omnigent": bridge.managed_mcp_relay_entry()})
    socket_root = tmp_path / "sockets"
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(socket_root))
    managed_dir = str((tmp_path / "etc-claude-code").resolve())
    workspace = tmp_path / "work"
    workspace.mkdir()
    launchers: dict[str, SandboxPolicy] = {}

    def record_launcher(
        target: str, policy: SandboxPolicy, *, cwd=None, env_overrides=None
    ) -> str:
        assert cwd == str(workspace.resolve())
        path = tmp_path / f"launcher-{len(launchers)}.sh"
        path.write_text("")
        launchers[str(path)] = policy
        return str(path)

    base = SandboxPolicy(
        backend_type=backend,
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    prefix = "omnigent.inner.claude_sdk_executor"
    monkeypatch.setattr(f"{prefix}._find_system_claude", lambda: "/usr/bin/claude")
    monkeypatch.setattr(f"{prefix}.resolve_sandbox", lambda spec, cwd: base)
    monkeypatch.setattr(f"{prefix}._claude_internal_write_roots", list)
    monkeypatch.setattr(f"{prefix}._claude_internal_write_files", list)
    monkeypatch.setattr(
        f"{prefix}.resolve_claude_model_access",
        lambda *args, **kwargs: ClaudeModelAccess(
            "https://model.test",
            "x-api-key",
            lambda: "synthetic-key",
            static_credential_value="synthetic-key",
        ),
    )
    monkeypatch.setattr(f"{prefix}.create_exec_launcher", record_launcher)
    executor = ClaudeSDKExecutor(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(type=backend, allow_network=True),
        )
    )
    base_launcher = executor._cli_path

    async def tool_executor(name: str, arguments: dict) -> dict:
        return {}

    def relay_dirs(client) -> tuple[str, str]:
        env = client.options.env
        return (
            str(Path(env[bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV]).resolve()),
            str(Path(env[bridge.MANAGED_MCP_RELAY_SOCKET_DIR_ENV]).resolve()),
        )

    executor._tool_executor = tool_executor
    tools = [{"name": "sys_ping", "parameters": {"type": "object", "properties": {}}}]
    with patch(f"{prefix}._ensure_sdk", return_value=_make_recovery_fake_sdk()):
        clients = {key: await _managed_turn(executor, key, tools) for key in ("one", "two")}
        for key, client in clients.items():
            prepared = executor._prepared_cli
            assert prepared is not None and prepared._egress_handle is not None
            token = prepared._egress_handle.auth_token
            assert token is not None
            settings_path = Path(client.options.settings)
            assert settings_path.parent == prepared._runtime_tmpdir
            assert settings_path.stat().st_mode & 0o777 == 0o600
            settings = json.loads(settings_path.read_text())
            assert token in settings["env"]["HTTPS_PROXY"]
            assert token not in json.dumps(client.options.env)
            assert client.options.cli_path != base_launcher
            own_bridge, own_socket = relay_dirs(client)
            other_bridge, other_socket = relay_dirs(clients["two" if key == "one" else "one"])
            reads, writes, text = _sandbox_grants(
                backend, launchers[client.options.cli_path], workspace
            )
            assert {own_bridge, own_socket} <= writes
            assert managed_dir in reads
            # Other sessions' relay tokens and sockets stay out of reach, as do the roots.
            assert other_bridge not in text and other_socket not in text
            shared_roots = {str(Path(own_bridge).parent), str(socket_root.resolve())}
            assert not shared_roots & (reads | writes)
        launcher = Path(clients["one"].options.cli_path)
        one_settings = Path(clients["one"].options.settings)
        two_settings = Path(clients["two"].options.settings)
        own_bridge, own_socket = relay_dirs(clients["one"])
        await executor.close_session("one")
        assert not launcher.exists()
        assert not one_settings.exists()
        assert two_settings.exists()
        assert not Path(own_bridge).exists() and not Path(own_socket).exists()
        await executor.close_session("two")
        assert not two_settings.exists()


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("sandbox-exec"), reason="needs macOS Seatbelt"
)
def test_seatbelt_relay_answers_with_its_control_socket_dir_still_uncreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seatbelt denies writes outside the launcher's grants, so ``serve-mcp`` must find
    its control-socket directory already granted rather than create the shared root."""
    import asyncio

    from omnigent.harnesses.claude_native import bridge
    from omnigent.inner.claude_sdk_executor import _client_cli_sandbox, _ManagedMcpRelay
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import (
        create_exec_launcher,
        resolve_sandbox,
        with_additional_read_roots,
    )

    # Short, because a Unix socket path is capped at 104 bytes on macOS.
    scratch = Path(tempfile.mkdtemp(prefix="og-", dir="/tmp"))
    socket_root = scratch / "s"
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(socket_root))
    workspace = scratch / "w"
    workspace.mkdir()
    spec = OSEnvSpec(
        type="caller_process",
        cwd=str(workspace),
        sandbox=OSEnvSandboxSpec(type="darwin_seatbelt", allow_network=True),
    )
    # The checkout is an editable install outside the venv; grant it as an install would be.
    base = with_additional_read_roots(
        resolve_sandbox(spec, workspace), [Path(__file__).resolve().parents[2]]
    )
    loop = asyncio.new_event_loop()

    async def tool_executor(name: str, arguments: dict) -> dict:
        return {}

    tools = [{"name": "sys_ping", "description": "Ping.", "parameters": {"type": "object"}}]
    relay = _ManagedMcpRelay(tools, tool_executor, loop)
    launcher = None
    try:
        policy = _client_cli_sandbox(
            base,
            managed_config_dirs=[],
            bridge_dir=relay.bridge_dir,
            socket_dir=relay.socket_dir,
        )
        # The sandboxed CLI starts the entry's command with the entry's env on top of
        # its own, so the launcher runs ``env`` to apply it after the sandbox's setup.
        launcher = create_exec_launcher("/usr/bin/env", policy)
        entry = bridge.managed_mcp_relay_entry()
        env = {**os.environ, **relay.env}

        def expand(value: str) -> str:
            return expand_entry_value(value, env)

        child = subprocess.Popen(
            [
                launcher,
                *(f"{key}={expand(value)}" for key, value in entry["env"].items()),
                expand(entry["command"]),
                *(expand(arg) for arg in entry["args"]),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
            cwd=workspace,
        )
        try:
            write_json_line(
                child.stdin, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            )
            assert "result" in read_json_line(child.stdout, timeout_s=30)
            write_json_line(
                child.stdin, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            )
            listed = read_json_line(child.stdout, timeout_s=30)["result"]["tools"]
            assert [tool["name"] for tool in listed] == ["sys_ping"]
        finally:
            terminate_process(child, timeout_s=5)
    finally:
        relay.close()
        loop.close()
        if launcher is not None:
            os.unlink(launcher)
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("bwrap"), reason="needs bubblewrap on Linux"
)
def test_bwrap_cli_reaches_its_own_relay_bridge_but_not_another_sessions(tmp_path: Path) -> None:
    from omnigent.harnesses.claude_native.bridge import prepare_acp_mcp_bridge_dir
    from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
    from omnigent.inner.claude_sdk_executor import _client_cli_sandbox
    from omnigent.inner.sandbox import SandboxPolicy

    own, other = prepare_acp_mcp_bridge_dir(), prepare_acp_mcp_bridge_dir()
    try:
        base = SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        )
        probe = (
            'cat "$1/bridge.json" >/dev/null && echo own-readable; '
            'touch "$1/server.json" && echo own-writable; '
            'cat "$2/bridge.json" >/dev/null 2>&1 && echo other-readable || echo other-hidden'
        )
        argv = BwrapSandboxBackend().wrap_launcher_argv(
            ["/bin/sh", "-c", probe, "probe", str(own), str(other)],
            _client_cli_sandbox(base, managed_config_dirs=[], bridge_dir=own),
            tmp_path,
        )
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        assert completed.stdout.split() == ["own-readable", "own-writable", "other-hidden"], (
            completed.stderr
        )
    finally:
        shutil.rmtree(own, ignore_errors=True)
        shutil.rmtree(other, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["tools", "tool-executor"])
async def test_a_cli_without_its_own_relay_cannot_reach_an_inherited_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str
) -> None:
    """The SDK merges the parent environment into the CLI's, so relay variables inherited
    from an enclosing session must be blanked, or the managed entry would reach its bridge."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    _deploy_managed_mcp(tmp_path, monkeypatch, {"omnigent": bridge.managed_mcp_relay_entry()})
    for name in _RELAY_ENV_NAMES:
        monkeypatch.setenv(name, f"/parent-session/{name}")
    executor = ClaudeSDKExecutor()

    async def tool_executor(name: str, arguments: dict) -> dict:
        return {}

    if missing != "tool-executor":
        executor._tool_executor = tool_executor
    tools = [] if missing == "tools" else [{"name": "sys_ping", "parameters": {}}]
    with patch(
        "omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_make_recovery_fake_sdk()
    ):
        client = await _managed_turn(executor, "child", tools)
        # The child environment the SDK builds: the parent's, overlaid with options.env.
        effective = {**os.environ, **client.options.env}
        assert {name: effective[name] for name in _RELAY_ENV_NAMES} == dict.fromkeys(
            _RELAY_ENV_NAMES, ""
        )
        await executor.close_session("child")


def test_resolve_sandbox_cwd_roots_relative_at_runner_workspace(monkeypatch) -> None:
    """A relative ``os_env.cwd`` (notably the default ``"."``) resolves
    against ``OMNIGENT_RUNNER_WORKSPACE`` — not the daemon's process cwd
    — so the sandbox root matches the tmux terminal and never falls back
    to ``$HOME``. Absolute paths keep their root and are resolved by
    ``Path.resolve(strict=False)``."""
    from omnigent.inner.claude_sdk_executor import _resolve_sandbox_cwd

    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", "/home/bobby/code/agents")
    monkeypatch.chdir("/tmp")

    # ``_resolve_sandbox_cwd`` ends in ``Path.resolve(strict=False)``. On macOS,
    # these literal paths route through firmlinks (``/home`` -> the automounter,
    # ``/tmp`` -> ``/private/tmp``), so compare against the same resolution
    # instead of literal strings. On Linux both sides are identical.
    workspace = Path("/home/bobby/code/agents").resolve(strict=False)
    assert _resolve_sandbox_cwd(".") == workspace
    assert _resolve_sandbox_cwd(None) == workspace
    assert _resolve_sandbox_cwd("src") == (workspace / "src").resolve(strict=False)
    assert _resolve_sandbox_cwd("/etc/foo") == Path("/etc/foo").resolve(strict=False)

    session = workspace / "session"
    for declared, selected, expected in (
        (None, session, session),
        (".", session, session),
        ("repo", session, session),
        ("./project", workspace, workspace / "project"),
        ("./project", session, session),
        ("repo", workspace.parent / "session", workspace.parent / "session"),
        (str(workspace), workspace / "project", workspace / "project"),
    ):
        assert _resolve_sandbox_cwd(declared, selected_cwd=str(selected)) == expected

    # No workspace set → falls back to the process cwd (prior behavior).
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE", raising=False)
    assert _resolve_sandbox_cwd(".") == Path("/tmp").resolve(strict=False)


@pytest.mark.parametrize("bypass", ["1", "true", "yes"])
def test_prepare_claude_cli_path_rejects_bypass_for_requested_sandbox(monkeypatch, bypass) -> None:
    from omnigent.inner.claude_sdk_executor import prepare_claude_cli_path

    monkeypatch.setenv("OMNIGENT_CLAUDE_SDK_NO_SANDBOX", bypass)
    launcher = Mock()
    monkeypatch.setattr("omnigent.inner.claude_sdk_executor.create_exec_launcher", launcher)
    with pytest.raises(OSError, match="conflicts with the requested sandbox"):
        prepare_claude_cli_path("/usr/bin/claude", _wrap_probe_spec())
    launcher.assert_not_called()


def test_prepare_tight_cli_process_bypasses_wrapper_when_env_set(monkeypatch) -> None:
    """``prepare_tight_cli_process`` must also honor the bypass env."""
    from omnigent.inner.claude_sdk_executor import prepare_tight_cli_process

    monkeypatch.setenv("OMNIGENT_CLAUDE_SDK_NO_SANDBOX", "1")

    def _fail_if_called(*args, **kwargs) -> str:
        raise AssertionError("create_exec_launcher must not be called when bypass is enabled")

    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor.create_exec_launcher",
        _fail_if_called,
    )

    prepared = prepare_tight_cli_process("/usr/bin/claude")
    assert (prepared.cli_path, prepared.sandbox) == ("/usr/bin/claude", None)


def _wrap_probe_spec(*, allow_network: bool = True):
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    return OSEnvSpec(
        type="caller_process",
        cwd="/tmp/work",
        sandbox=OSEnvSandboxSpec(
            type="linux_bwrap",
            read_paths=["."],
            write_paths=["."],
            allow_network=allow_network,
        ),
    )


def _active_policy(*, allow_network: bool = True):
    from omnigent.inner.sandbox import SandboxPolicy

    return SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[Path("/tmp/work")],
        write_roots=[Path("/tmp/work")],
        write_files=[],
        allow_network=allow_network,
    )


@pytest.mark.parametrize("noop", [False, True])
def test_prepare_claude_cli_path_rejects_failed_wrap_probe(noop: bool) -> None:
    from omnigent.inner.claude_sdk_executor import prepare_claude_cli_path

    backend = Mock()
    backend.wrap_launcher_argv.side_effect = (
        (lambda argv, *args, **kwargs: argv) if noop else OSError("cannot wrap CLI")
    )
    with (
        patch("omnigent.inner.claude_sdk_executor.resolve_sandbox", return_value=_active_policy()),
        patch("omnigent.inner.claude_sdk_executor.get_backend", return_value=backend),
        patch("omnigent.inner.claude_sdk_executor.create_exec_launcher") as launcher,
        pytest.raises(OSError, match="cannot contain" if noop else "cannot wrap CLI"),
    ):
        prepare_claude_cli_path("/usr/bin/claude", _wrap_probe_spec())
    launcher.assert_not_called()


@pytest.mark.parametrize(
    ("launcher_error", "default_guidance"),
    [
        ("untrusted runtime", None),
        (
            "mutable hard-link alias for trusted runtime",
            "uv tool upgrade --reinstall --link-mode copy",
        ),
        ("unsupported .pth startup form", "Remove the unsupported Python startup hook"),
    ],
)
def test_launcher_integrity_failure_stops_default_and_explicit_cli(
    monkeypatch, launcher_error: str, default_guidance: str | None
) -> None:
    from omnigent.inner import claude_sdk_executor as claude

    monkeypatch.setattr(claude.sys, "platform", "linux")
    monkeypatch.setattr(claude.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr(claude, "resolve_sandbox", lambda *_: _active_policy())
    backend = Mock()
    backend.wrap_launcher_argv.return_value = ["sandboxed", "/usr/bin/claude"]
    monkeypatch.setattr(claude, "get_backend", lambda _: backend)
    launcher = Mock(side_effect=OSError(launcher_error))
    monkeypatch.setattr(claude, "create_exec_launcher", launcher)

    with pytest.raises(OSError) as default_error:
        claude.prepare_tight_cli_process("/usr/bin/claude", cwd="/tmp/work")
    assert launcher_error in str(default_error.value)
    if default_guidance is not None:
        assert "Default Claude CLI sandbox startup failed" in str(default_error.value)
        assert default_guidance in str(default_error.value)
    with pytest.raises(OSError) as explicit_error:
        claude.prepare_claude_cli_path("/usr/bin/claude", _wrap_probe_spec())
    assert str(explicit_error.value) == launcher_error
    assert launcher.call_count == 2


def test_default_cli_process_falls_back_only_when_backend_is_unavailable(monkeypatch) -> None:
    from omnigent.inner import claude_sdk_executor as claude

    monkeypatch.setattr(claude.sys, "platform", "linux")
    monkeypatch.setattr(claude.shutil, "which", lambda _: None)
    resolver = Mock()
    monkeypatch.setattr(claude, "resolve_sandbox", resolver)
    launcher = Mock()
    monkeypatch.setattr(claude, "create_exec_launcher", launcher)

    optional = claude.prepare_tight_cli_process("/usr/bin/claude", cwd="/tmp/work")
    assert optional.cli_path == "/usr/bin/claude"
    assert not optional.enable_native_tools
    assert not optional.sandboxed
    resolver.assert_not_called()
    launcher.assert_not_called()


def test_default_cli_process_rejects_resolution_failure_when_backend_exists(monkeypatch) -> None:
    from omnigent.inner import claude_sdk_executor as claude

    monkeypatch.setattr(claude.sys, "platform", "linux")
    monkeypatch.setattr(claude.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr(claude, "resolve_sandbox", Mock(side_effect=OSError("invalid policy")))
    launcher = Mock()
    monkeypatch.setattr(claude, "create_exec_launcher", launcher)

    with pytest.raises(OSError, match="invalid policy"):
        claude.prepare_tight_cli_process("/usr/bin/claude", cwd="/tmp/work")
    launcher.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("permission_mode", ["default", "auto"], ids=["consented", "preapproved"])
async def test_sandboxed_sdk_exposes_bash_for_skill_expansion(
    monkeypatch, permission_mode, db_uri
) -> None:
    from uuid import uuid4

    from claude_agent_sdk import HookMatcher as SdkHookMatcher
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    from omnigent.inner.claude_sdk_executor import (
        ClaudeSDKExecutor,
        PreparedClaudeCli,
        _RelayConsents,
    )
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.automation_review import automation_delete_task

    captured_options = {}
    clients = []

    class _ResultMessage:
        session_id = "sandboxed-skill"
        result = "done"

    class _FakeSDK(_sdk_types(), _SDKTools):
        ResultMessage = _ResultMessage
        HookMatcher = SdkHookMatcher

        class ClaudeSDKClient(_SDKClient):
            def __init__(self, options, transport=None):
                self.options = options
                self.prompts = []
                self.closed = False
                clients.append(self)
                captured_options["tools"] = options.tools
                captured_options["allowed_tools"] = options.allowed_tools
                captured_options["hooks"] = options.hooks

            async def query(self, prompt, session_id="default"):
                self.prompts.append(
                    prompt if isinstance(prompt, str) else [item async for item in prompt]
                )

            async def disconnect(self):
                self.closed = True

            async def receive_response(self):
                yield _ResultMessage()

    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor._find_system_claude", lambda: "/bin/claude"
    )
    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor.prepare_claude_cli_path",
        lambda *args, **kwargs: PreparedClaudeCli("/bin/wrapped", True, sandboxed=True),
    )
    executor = ClaudeSDKExecutor(os_env=OSEnvSpec(), permission_mode=permission_mode)

    async def policy(*_args):
        return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW", reason="")

    approved = False

    async def consent(*_args):
        return approved

    executor._policy_evaluator = policy
    executor._elicitation_handler = consent
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    target = automation_delete_task(db_uri)

    async def execute(name, arguments):
        saved = (
            tasks.create(uuid4().hex, user_id=target.user_id, **arguments)
            if name == "sys_scheduled_task_create"
            else tasks.update(**arguments)
        )
        return {"id": saved.id}

    relay = executor._consented_relay_executor(execute, _RelayConsents())
    monkeypatch.setattr("omnigent.inner.claude_sdk_executor._ensure_sdk", lambda: _FakeSDK)
    try:
        tools = [
            {"name": name, "description": "Tool", "parameters": {"type": "object"}}
            for name in ("sys_ping", "sys_scheduled_task_create", "sys_scheduled_task_update")
        ]
        messages = []
        for text, signal, delegates, approved in (
            ("initial user request", True, True, False),
            ("scheduled fire", None, True, False),
            ("next user request", False, False, False),
            ("scheduled fire without delegation", None, False, False),
            ("activation changed", True, True, False),
            ("activation revoked", False, False, False),
            ("ordinary approval", False, False, True),
            ("approval declined", None, False, False),
        ):
            messages.append({"role": "user", "content": text, "session_id": "sandboxed-skill"})
            events = [
                event
                async for event in executor.run_turn(
                    messages, tools, "", config=ExecutorConfig(factory_role_automation=signal)
                )
            ]
            assert isinstance(events[-1], TurnComplete)
            assert len(clients) == 1
            assert not clients[0].closed
            for tool in tools[1:]:
                name = tool["name"]
                arguments = {"name": text}
                if name == "sys_scheduled_task_create":
                    arguments.update(
                        prompt="Review results",
                        rrule="FREQ=HOURLY",
                        agent_id=target.agent_id,
                        timezone="UTC",
                    )
                else:
                    arguments["scheduled_task_id"] = target.id
                if permission_mode == "default":
                    verdict = await clients[0].options.can_use_tool(
                        f"mcp__omnigent__{name}", arguments, None
                    )
                    assert isinstance(
                        verdict,
                        PermissionResultAllow if delegates or approved else PermissionResultDeny,
                    ), text
                before = tasks.list()
                result = await relay(name, arguments)
                if permission_mode == "auto" or delegates or approved:
                    assert tasks.get(result["id"]).name == text
                else:
                    assert tasks.list() == before
                    assert result.get("blocked") is True
            messages.append({"role": "assistant", "content": "done"})
        assert captured_options["tools"] == ["Skill", "ToolSearch", "Bash"]
        expected_allowed = (
            [f"mcp__omnigent__{tool['name']}" for tool in tools]
            if permission_mode == "auto"
            else []
        )
        assert captured_options["allowed_tools"] == expected_allowed
        assert any(m.matcher == "Bash" for m in captured_options["hooks"]["PreToolUse"])
        assert "initial user request" not in json.dumps(clients[0].prompts[1])
        assert "scheduled fire" not in json.dumps(clients[0].prompts[2])
    finally:
        await executor.close()


@pytest.mark.parametrize(
    "cwd_source",
    [
        "default",
        "default_allow_network",
        "spec_relative",
        "explicit_conflict",
    ],
)
def test_prepare_claude_cli_path_probe_passes_target_and_still_wraps(
    monkeypatch, tmp_path: Path, cwd_source: str
) -> None:
    """
    The probe uses the CLI target and policy even when networking is denied.
    A passing probe must still produce a contained launcher with native tools.
    """
    from omnigent.inner.claude_sdk_executor import prepare_claude_cli_path

    allow_network = cwd_source == "default_allow_network"
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    spec = _wrap_probe_spec(allow_network=allow_network)
    cwd = None
    if cwd_source in ("default", "default_allow_network"):
        spec.cwd = None
        expected_cwd = tmp_path
    elif cwd_source == "spec_relative":
        spec.cwd = "repo"
        expected_cwd = tmp_path / "repo"
    else:
        spec.cwd = str(tmp_path / "other")
        expected_cwd = tmp_path / "repo"
        cwd = str(expected_cwd)

    resolve = Mock(return_value=_active_policy(allow_network=allow_network))
    monkeypatch.setattr("omnigent.inner.claude_sdk_executor.resolve_sandbox", resolve)

    backend = Mock()
    backend.wrap_launcher_argv.side_effect = lambda argv, *args, **kwargs: [
        "bwrap",
        "--",
        *argv,
    ]

    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor.get_backend",
        lambda name: backend,
    )
    launcher = Mock(return_value="/tmp/launcher")
    monkeypatch.setattr(
        "omnigent.inner.claude_sdk_executor.create_exec_launcher",
        launcher,
    )

    if cwd_source == "explicit_conflict":
        with pytest.raises(ValueError, match="working directory conflicts"):
            prepare_claude_cli_path("/usr/bin/claude", spec, cwd=cwd)
        resolve.assert_not_called()
        backend.wrap_launcher_argv.assert_not_called()
        launcher.assert_not_called()
        return
    prepared = prepare_claude_cli_path("/usr/bin/claude", spec, cwd=cwd)

    assert prepared.cli_path == "/tmp/launcher"
    assert prepared.enable_native_tools is True
    resolve.assert_called_once_with(spec, expected_cwd)
    assert prepared.cwd == str(expected_cwd)
    assert backend.wrap_launcher_argv.call_args.args[2] == expected_cwd
    backend.wrap_launcher_argv.assert_called_once()
    assert backend.wrap_launcher_argv.call_args.kwargs["target"] == "/usr/bin/claude", (
        "The probe must exercise the target lane run_launcher will use."
    )
    assert backend.wrap_launcher_argv.call_args.args[1].allow_network is allow_network
    launcher.assert_called_once()
    assert launcher.call_args.args[0] == "/usr/bin/claude"
    assert launcher.call_args.args[1].allow_network is allow_network
    assert prepared.sandbox is not None
    assert prepared.sandbox.allow_network is allow_network


# ---------------------------------------------------------------------------
# Tests: _to_anthropic_content_blocks
# ---------------------------------------------------------------------------


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def test_to_anthropic_content_blocks_pdf_uses_base64_source() -> None:
    """PDF input_file blocks must use ``source.type = "base64"`` — the
    only MIME Anthropic accepts for the base64 document source shape."""
    pdf_data = _b64(b"%PDF-1.4 fake pdf content".decode("latin-1"))
    blocks = [{"type": "input_file", "file_data": f"data:application/pdf;base64,{pdf_data}"}]
    result = _to_anthropic_content_blocks(blocks)
    assert len(result) == 1
    doc = result[0]
    assert doc["type"] == "document"
    assert doc["source"]["type"] == "base64"
    assert doc["source"]["media_type"] == "application/pdf"
    assert doc["source"]["data"] == pdf_data


def test_to_anthropic_content_blocks_markdown_uses_text_source() -> None:
    """Markdown input_file blocks must use ``source.type = "text"`` —
    Anthropic rejects ``base64`` source with non-PDF media types."""
    md_content = "# Hello\n\nThis is markdown."
    md_b64 = _b64(md_content)
    blocks = [{"type": "input_file", "file_data": f"data:text/markdown;base64,{md_b64}"}]
    result = _to_anthropic_content_blocks(blocks)
    assert len(result) == 1
    doc = result[0]
    assert doc["type"] == "document"
    assert doc["source"]["type"] == "text"
    assert doc["source"]["media_type"] == "text/plain"
    assert doc["source"]["data"] == md_content


def test_to_anthropic_content_blocks_plain_text_uses_text_source() -> None:
    """``text/plain`` input_file blocks must also use ``source.type = "text"``."""
    content = "just some plain text"
    b64 = _b64(content)
    blocks = [{"type": "input_file", "file_data": f"data:text/plain;base64,{b64}"}]
    result = _to_anthropic_content_blocks(blocks)
    assert len(result) == 1
    doc = result[0]
    assert doc["type"] == "document"
    assert doc["source"]["type"] == "text"
    assert doc["source"]["media_type"] == "text/plain"
    assert doc["source"]["data"] == content


# ---------------------------------------------------------------------------
# Tests: connect-failure stderr surfacing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["constructor", "connect"])
async def test_failed_brokered_cli_client_removes_settings_file(
    tmp_path: Path, fail_at: str
) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, PreparedClaudeCli

    class StubClient:
        def __init__(self, options: object, transport=None) -> None:
            if fail_at == "constructor":
                raise RuntimeError("client construction failed")

        async def connect(self) -> None:
            raise TimeoutError("client connection failed")

    class StubSDK:
        ClaudeSDKClient = StubClient

    executor = ClaudeSDKExecutor()
    executor._prepared_cli = PreparedClaudeCli(
        cli_path=None,
        enable_native_tools=False,
        _runtime_tmpdir=tmp_path,
        _egress_handle=SimpleNamespace(
            auth_token="synthetic-relay-token",
            relay_port=1234,
            ca_bundle_path=tmp_path / "ca.pem",
            stop=Mock(),
        ),
    )
    from claude_agent_sdk import ClaudeAgentOptions

    options = ClaudeAgentOptions()
    try:
        with (
            pytest.raises((RuntimeError, TimeoutError)),
            patch.object(executor, "_force_close_client", new_callable=AsyncMock),
        ):
            await executor._get_or_create_client(
                StubSDK,  # type: ignore[arg-type]
                session_key="test-session",
                options=options,
                model=None,
            )
        assert not list(tmp_path.glob("cli-settings-*.json"))
        assert not executor._clients
    finally:
        await executor.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_get_or_create_client_surfaces_cli_stderr_on_connect_error() -> None:
    """A non-timeout connect failure includes captured CLI stderr."""
    from omnigent.inner import claude_sdk_executor as ex
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _StubClient:
        def __init__(self, options: object, transport=None) -> None:
            self._stderr_cb = getattr(options, "stderr", None)
            self._query = None
            self._transport = None

        async def connect(self) -> None:
            if self._stderr_cb is not None:
                self._stderr_cb("unknown option '--no-session-persistence'\n")
            raise RuntimeError("Command failed with exit code 1; Check stderr output for details")

        async def disconnect(self) -> None:
            pass

    class _StubSDK:
        ClaudeSDKClient = _StubClient

    executor = ClaudeSDKExecutor()
    from claude_agent_sdk import ClaudeAgentOptions

    options = ClaudeAgentOptions()

    with (
        patch.object(
            ex, "ExecutorRuntimeConnection", wraps=ex.ExecutorRuntimeConnection
        ) as connections,
        pytest.raises(RuntimeError) as excinfo,
    ):
        await executor._get_or_create_client(
            _StubSDK,  # type: ignore[arg-type]
            session_key="test-session",
            options=options,
            model=None,
        )

    msg = str(excinfo.value)
    assert "unknown option" in msg, (
        f"Stderr not included in connect error.\nExpected 'unknown option' in: {msg!r}"
    )
    assert "Command failed" in msg, msg
    assert not executor._clients
    connections.assert_not_called()


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Tests: TurnComplete.usage populated from ResultMessage.usage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize(
    "replacement", ["none", "policy", "stream", "model", "request-denied", "response-denied"]
)
async def test_result_message_usage_populates_turn_complete_usage(
    replacement: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ResultMessage.usage`` flows through to ``TurnComplete.usage``.

    The claude-sdk executor must extract the provider-reported token counts
    from ``ResultMessage.usage`` and forward them via ``TurnComplete.usage``
    so the REPL context ring and ``/context`` command can display accurate
    per-turn fill without falling back to a local ``count_tokens()`` estimate.

    Regression guard: before this fix the executor yielded
    ``TurnComplete(response=..., usage=None)`` unconditionally, causing the
    context ring to stop updating after the first turn (the idle-event fallback
    only fired when ``host.tokens_used is None``, which was only true on the
    first turn once the local estimate had been set).
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent
    from claude_agent_sdk.types import SystemMessage as SDKSystemMessage

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import ExecutorError

    model_entered, model_released = asyncio.Event(), asyncio.Event()

    class _Sentinel:
        pass

    sdk_result = SDKResultMessage(
        subtype="result",
        session_id="s1",
        result="Hello",
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=1,
        usage={
            "input_tokens": 500,
            "output_tokens": 200,
            "cache_read_input_tokens": 50,
            "cache_creation_input_tokens": 0,
        },
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = SDKSystemMessage
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [sdk_result]

        class ClaudeSDKClient(_SDKClient):
            async def set_model(self, _model):
                model_entered.set()
                await model_released.wait()

            async def receive_response(self):
                if replacement == "stream":
                    await replace_client()
                if replacement == "policy":
                    yield SDKSystemMessage(subtype="compact_boundary", data={})
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor()
    retired = []
    checkpoint_reads: list[Mock] = []
    turn_task = None

    async def replace_client():
        session_key = next(iter(executor._clients))
        original = executor._clients.pop(session_key)
        retired.append(original)
        await executor._get_or_create_client(
            _FakeSDK, session_key=session_key, options=original.client.options, model=None
        )
        if replacement == "policy":
            successor = executor._clients[session_key]
            for state, generation in [(original, 3), (successor, 11)]:
                state.transcript.generation = generation
                state.transcript.token_count = generation * 100
                state.interrupted = True
                checkpoint = Mock(wraps=state.transcript.checkpoint_since)
                monkeypatch.setattr(state.transcript, "checkpoint_since", checkpoint)
                checkpoint_reads.append(checkpoint)

    async def evaluate_policy(phase, _data):
        denied_phase = {
            "request-denied": "PHASE_LLM_REQUEST",
            "response-denied": "PHASE_LLM_RESPONSE",
        }.get(replacement)
        if phase == denied_phase:
            await replace_client()
            return SimpleNamespace(action="POLICY_ACTION_DENY", reason="scripted refusal")
        if phase == "PHASE_LLM_REQUEST" and replacement == "policy":
            await replace_client()
        return SimpleNamespace(action="POLICY_ACTION_ALLOW")

    if replacement in {"policy", "request-denied", "response-denied"}:
        executor._policy_evaluator = evaluate_policy
    try:
        with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
            if replacement == "model":
                await executor._get_or_create_client(
                    _FakeSDK,
                    session_key="default",
                    options=SDKClaudeAgentOptions(),
                    model="before",
                )

            async def consume_turn():
                return [
                    event
                    async for event in executor.run_turn(
                        [{"role": "user", "content": "hi"}], [], ""
                    )
                ]

            async with asyncio.timeout(5):
                turn_task = asyncio.create_task(consume_turn())
                if replacement == "model":
                    await model_entered.wait()
                    await replace_client()
                    model_released.set()
                events = await turn_task
        current_state = next(iter(executor._clients.values()))
        current = current_state.runtime_connection
        assert current is not None
        if replacement == "policy":
            checkpoint_reads[0].assert_called_once_with(3)
            checkpoint_reads[1].assert_not_called()
            assert not retired[0].interrupted
            assert current_state.interrupted
            assert current_state.transcript.generation == 11
            assert current_state.transcript.token_count == 1100
    finally:
        model_released.set()
        if turn_task is not None and not turn_task.done():
            turn_task.cancel()
            await asyncio.gather(turn_task, return_exceptions=True)
        for state in retired:
            await state.client.disconnect()
        await executor.close()

    denied = replacement in {"request-denied", "response-denied"}
    turn = next(e for e in events if isinstance(e, ExecutorError if denied else TurnComplete))
    assert turn.runtime_connection is not None
    if replacement == "none":
        assert turn.runtime_connection is current
    else:
        assert len(retired) == 1
        assert turn.runtime_connection is retired[0].runtime_connection
        assert turn.runtime_connection.id != current.id
    if denied:
        assert isinstance(turn, ExecutorError) and turn.preserve_session
        assert "scripted refusal" in turn.message
        assert not any(isinstance(event, TurnComplete) for event in events)
        if replacement == "request-denied":
            assert turn.usage is None
            return

    # Provider-reported counts must appear verbatim — if this is None the
    # REPL context ring will never update after the first turn for claude-sdk.
    assert turn.usage is not None, (
        "TurnComplete.usage is None — ResultMessage.usage was not captured. "
        "The context ring and /context command will show stale data after "
        "the first turn."
    )

    # input_tokens / output_tokens must come through from ResultMessage.usage
    assert turn.usage["input_tokens"] == 500, (
        f"input_tokens {turn.usage['input_tokens']} != 500 — "
        "ResultMessage.usage['input_tokens'] was not forwarded."
    )
    assert turn.usage["output_tokens"] == 200, (
        f"output_tokens {turn.usage['output_tokens']} != 200 — "
        "ResultMessage.usage['output_tokens'] was not forwarded."
    )

    # total_tokens is computed as input + output so the toolbar ring can
    # use usage["total_tokens"] without also needing individual fields.
    assert turn.usage["total_tokens"] == 700, (
        f"total_tokens {turn.usage['total_tokens']} != 700 (500+200) — "
        "total_tokens must be computed as input_tokens + output_tokens."
    )

    # Cache fields pass through as-is so the server can persist them.
    assert turn.usage.get("cache_read_input_tokens") == 50, (
        f"cache_read_input_tokens {turn.usage.get('cache_read_input_tokens')} != 50 — "
        "extra usage keys from ResultMessage.usage should be forwarded verbatim."
    )

    # A one-call turn (num_turns=1): its total is that call's usage, so
    # context_tokens = input + cache_creation + cache_read + reply
    # (500 + 0 + 50 + 200). It differs from total_tokens (750 != 700) because
    # total ignores the cached prompt while context includes it. After a
    # compaction the total also holds the summarizing call, so it measures nothing.
    expected_context = None if replacement == "policy" else 750
    assert turn.usage.get("context_tokens") == expected_context, (
        f"context_tokens {turn.usage.get('context_tokens')} != {expected_context} — "
        "context_tokens must sum the call's input, cache buckets and reply."
    )

    # The resolved model is forwarded in usage so the server cost path can
    # price the turn even when the agent spec pins no llm.model. The key must
    # be present (here it's None — no model is configured in this unit test).
    assert "model" in turn.usage, (
        "TurnComplete.usage is missing the 'model' key — the server cost path "
        "relies on it to price relay turns whose spec pins no llm.model."
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_result_message_is_error_yields_executor_error() -> None:
    """``ResultMessage`` with ``is_error=True`` must surface as ``ExecutorError``.

    When the SDK signals a harness-level failure (e.g. expired login, not logged
    in), ``is_error`` is ``True`` and ``result`` carries the failure text.  The
    executor must route this into an ``ExecutorError`` — not store it as the
    assistant's response.

    Regression guard: before the fix, ``result`` was assigned to ``response_text``
    unconditionally, so the failure appeared as an assistant message with no error
    item and no log line.
    """
    from unittest.mock import patch

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import ExecutorError, TurnComplete

    executor = ClaudeSDKExecutor()
    fake_sdk = _failed_result_sdk("Not logged in · Please run /login")
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors, (
        "Expected at least one ExecutorError for is_error=True ResultMessage, got none. "
        "The failure text must not be stored as assistant content."
    )
    assert "Not logged in" in errors[0].message, (
        f"ExecutorError.message {errors[0].message!r} does not contain the failure text."
    )
    assert errors[0].runtime_connection is not None
    assert errors[0].runtime_connection.harness == "claude-sdk"

    # Must not also appear as assistant content
    turns = [e for e in events if isinstance(e, TurnComplete)]
    for t in turns:
        assert "Not logged in" not in (t.response or ""), (
            "Failure text must not appear in TurnComplete.response"
            " — it leaked as assistant content."
        )


@pytest.mark.parametrize(
    "result_text",
    [
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        "Not logged in · Please run /login",
        "Login expired · Please run `/login`",
        "OAuth token revoked · Please run /login",
        "Invalid API key · Please run /login",
        "Authentication failed: invalid or missing API key",
        "Not signed in. Run /login, then retry.",
        "Please run /login to sign in again.",
        "Please run /login to authenticate, or check your authentication settings.",
        "Your account does not have access to Claude. Please login again or contact your "
        "administrator.",
        "Your organization has disabled API key authentication · Run /login to sign in "
        "with your claude.ai account",
        "The claude.ai credential is expired or revoked, and /login requires an interactive "
        "terminal",
    ],
)
def test_claude_auth_failure_text_matches_claude_code_wording(result_text: str) -> None:
    from omnigent.inner.claude_sdk_executor import is_claude_auth_failure_text

    assert is_claude_auth_failure_text(result_text)


@pytest.mark.parametrize(
    "result_text",
    [
        "Prompt is too long",
        "Error: tool execution failed",
        "claude-sdk harness error",
        # A bare /login suggestion is not an authentication failure.
        "Credit balance too low · Run /login to switch accounts",
        "Run /login to enroll it as a trusted device",
        "Please run `/login` to enroll this device",
        # Signing in again can't fix a full disk, so this must not point at /login.
        "Failed to refresh OAuth token: the disk that holds the Claude Code config directory "
        "(~/.claude by default), or your disk quota on it, is full. Delete files you no longer "
        "need on that disk and retry; signing in again won't help",
    ],
)
def test_claude_auth_failure_text_ignores_other_failures(result_text: str) -> None:
    from omnigent.inner.claude_sdk_executor import is_claude_auth_failure_text

    assert not is_claude_auth_failure_text(result_text)


def _failed_result_sdk(result_text: str):
    """Scripted SDK whose only message is a ``ResultMessage`` with ``is_error=True``."""
    from claude_agent_sdk.types import ClaudeAgentOptions as SDKClaudeAgentOptions
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    class _Sentinel:
        pass

    sdk_result = SDKResultMessage(
        subtype="success",
        session_id="s1",
        result=result_text,
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=True,
        num_turns=1,
        usage=None,
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [sdk_result]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    return _FakeSDK


async def _only_executor_error(executor, fake_sdk):
    from unittest.mock import patch

    from omnigent.inner.executor import ExecutorError

    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert len(errors) == 1, events
    return errors[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize(
    ("result", "errors", "subtype", "expected"),
    [
        (
            None,
            ["Reached maximum number of turns (1)"],
            "error_max_turns",
            "Reached maximum number of turns (1)",
        ),
        (
            "fallback",
            ["First error", "Second error"],
            "error_during_execution",
            "First error; Second error",
        ),
        ("failure details", [], "error_during_execution", "failure details"),
        (None, ["", "  "], "error_max_turns", "error_max_turns"),
        (None, None, "success", "claude-sdk harness error"),
    ],
)
async def test_result_error_preserves_cli_diagnostics(result, errors, subtype, expected):
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    fake_sdk = _failed_result_sdk(result)
    fake_sdk.messages[0].errors = errors
    fake_sdk.messages[0].subtype = subtype
    error = await _only_executor_error(ClaudeSDKExecutor(), fake_sdk)
    assert error.message == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        # An expired login whose refresh waited out another process's refresh lock.
        "Failed to refresh OAuth token: another Claude Code process is refreshing it or exited "
        "mid-refresh. This is usually transient; retry in a minute, and if it persists close "
        "other Claude Code processes or sign in again",
    ],
)
async def test_result_message_auth_failure_names_the_fix(failure: str) -> None:
    """Claude Code's own login failure surfaces with a headline and a next step.

    Without a gateway the harness runs on Claude Code's claude.ai login, so the
    remediation must point at that login rather than at a gateway.
    """
    from omnigent.inner.claude_sdk_executor import (
        CLAUDE_AUTH_FAILED_CODE,
        CLAUDE_AUTH_FAILED_TITLE,
        ClaudeSDKExecutor,
    )

    error = await _only_executor_error(ClaudeSDKExecutor(), _failed_result_sdk(failure))

    assert error.code == CLAUDE_AUTH_FAILED_CODE
    assert error.title == CLAUDE_AUTH_FAILED_TITLE
    assert error.remediation is not None
    assert "claude auth login" in error.remediation
    assert "setup" in error.remediation
    assert "databrickscfg" not in error.remediation
    # Message-only clients (REPL, SDK stream) still get Claude's text and the next step.
    assert error.message.startswith(failure)
    assert error.remediation in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("executor_kwargs", "expected", "unexpected"),
    [
        pytest.param(
            {"gateway": True}, "databrickscfg", "claude auth login", id="databricks-profile"
        ),
        pytest.param(
            {
                "gateway": True,
                "gateway_host": "https://gateway.example.com",
                "base_url_override": "https://gateway.example.com/anthropic",
                "gateway_auth_command": "printf token",
            },
            "ANTHROPIC_BASE_URL",
            "databrickscfg",
            id="generic-gateway",
        ),
    ],
)
async def test_result_message_auth_failure_remediation_follows_the_transport(
    executor_kwargs: dict[str, object], expected: str, unexpected: str
) -> None:
    """On a gateway the next step names that gateway's credential, not a claude.ai login."""
    from unittest.mock import patch

    from omnigent.inner.claude_sdk_executor import CLAUDE_AUTH_FAILED_CODE, ClaudeSDKExecutor

    with patch(
        "omnigent.inner.claude_sdk_executor._resolve_gateway_env",
        return_value={
            "ANTHROPIC_BASE_URL": "https://host/ai-gateway/anthropic",
            "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
            "OMNIGENT_CLAUDE_API_KEY_HELPER": "databricks auth token ...",
        },
    ):
        executor = ClaudeSDKExecutor(**executor_kwargs)
    error = await _only_executor_error(
        executor, _failed_result_sdk("Failed to authenticate: invalid or missing API key")
    )

    assert error.code == CLAUDE_AUTH_FAILED_CODE
    assert error.remediation is not None
    assert expected in error.remediation
    assert unexpected not in error.remediation
    assert error.remediation in error.message


@pytest.mark.asyncio
async def test_endpoint_not_found_retry_stays_unclassified() -> None:
    """A 404 api_retry ends the turn with the endpoint hint and no authentication code."""
    from claude_agent_sdk.types import ClaudeAgentOptions as SDKClaudeAgentOptions
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent
    from claude_agent_sdk.types import SystemMessage as SDKSystemMessage

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _Sentinel:
        pass

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        ResultMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = SDKSystemMessage
        StreamEvent = SDKStreamEvent
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [
            SDKSystemMessage(
                subtype="api_retry",
                data={
                    "type": "system",
                    "subtype": "api_retry",
                    "attempt": 1,
                    "max_retries": 10,
                    "retry_delay_ms": 500,
                    "error_status": 404,
                    "error": "not_found_error",
                },
            )
        ]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    error = await _only_executor_error(ClaudeSDKExecutor(), _FakeSDK)

    assert "endpoint was not found" in error.message
    assert "ANTHROPIC_BASE_URL" in error.message
    assert error.code is None
    assert error.remediation is None


@pytest.mark.asyncio
async def test_result_message_other_failure_stays_unclassified() -> None:
    """A failed result that is not about authentication keeps the generic error path."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    error = await _only_executor_error(
        ClaudeSDKExecutor(), _failed_result_sdk("Prompt is too long")
    )

    assert error.message == "Prompt is too long"
    assert error.code is None
    assert error.title is None
    assert error.remediation is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "login_command"),
    [
        ("oss", "databricks auth login --profile oss"),
        (None, "databricks auth login --host https://host"),
    ],
)
async def test_failing_api_key_helper_is_an_auth_error_not_a_reply(
    profile: str | None, login_command: str
) -> None:
    """An empty gateway ``apiKeyHelper`` token fails the turn with a re-login hint.

    The Claude CLI answers a helper that prints no token with a ``<synthetic>``
    assistant message carrying ``error`` and then an ``is_error`` result. If this
    regresses, that CLI text streams out as the reply (``omnigent run -p`` prints
    it and exits 0) and the user is told to "Run /status", which they cannot.
    """
    from claude_agent_sdk.types import AssistantMessage as SDKAssistantMessage
    from claude_agent_sdk.types import ClaudeAgentOptions as SDKClaudeAgentOptions
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent
    from claude_agent_sdk.types import TextBlock as SDKTextBlock
    from claude_agent_sdk.types import ThinkingBlock as SDKThinkingBlock
    from claude_agent_sdk.types import ToolUseBlock as SDKToolUseBlock

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    cli_text = (
        "Your apiKeyHelper script is failing · This usually means you need to "
        "re-authenticate with your provider · Run /status to see the script's error output"
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = SDKAssistantMessage
        TextBlock = SDKTextBlock
        ThinkingBlock = SDKThinkingBlock
        ToolUseBlock = SDKToolUseBlock
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [
            SDKAssistantMessage(
                content=[SDKTextBlock(text=cli_text)],
                model="<synthetic>",
                error="invalid_request",
            ),
            SDKResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=0,
                is_error=True,
                num_turns=1,
                session_id="s1",
                result=cli_text,
                api_error_status=403,
            ),
        ]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    with patch(
        "omnigent.inner.claude_sdk_executor._resolve_gateway_env",
        return_value={
            "ANTHROPIC_BASE_URL": "https://host/ai-gateway/anthropic",
            "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
            "OMNIGENT_CLAUDE_API_KEY_HELPER": "databricks auth token ...",
        },
    ):
        # A pinned model skips live model discovery against the real ~/.databrickscfg.
        executor = ClaudeSDKExecutor(
            gateway=True, databricks_profile=profile, model="databricks-claude-sonnet-5-5"
        )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [e async for e in executor.run_turn([{"role": "user", "content": "hi"}], [], "")]

    streamed = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert "apiKeyHelper" not in streamed, "the CLI's error text streamed out as the reply"
    assert not [e for e in events if isinstance(e, TurnComplete)]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert len(errors) == 1
    message = errors[0].message
    assert message.startswith("Claude SDK provider authentication failed (status=403)")
    assert "apiKeyHelper script is failing" in message
    assert f"`{login_command}`" in message


@pytest.mark.asyncio
async def test_context_tokens_uses_last_call_not_cumulative_on_multi_iteration_turn() -> None:
    """``context_tokens`` must reflect the LAST API call, not the cumulative sum.

    A single user turn can drive several internal API calls (the SDK's
    tool-use loop). ``ResultMessage.usage`` reports the CUMULATIVE usage
    across all of them, so its ``input_tokens`` / cache buckets are the
    sum of every iteration's prompt. Since each iteration re-sends the
    whole (growing) conversation, summing the prompt side K-fold
    over-counts context — which surfaced as the toolbar context ring
    spiking up during a tool-using turn and snapping back down on the
    next plain turn.

    Context-window FILL is a single prompt's size, not a billing sum: the
    final call's prompt already contains the full conversation that carries
    into the next turn. The executor captures each ``message_start``'s
    per-call usage and uses the LAST one for ``context_tokens`` (mirroring
    the openai-agents executor's ``raw_responses[-1]`` choice), while still
    reporting the cumulative totals for billing.

    Regression guard: before this fix ``context_tokens`` was
    ``cumulative_input + cumulative_cache_read`` (= 21100 here), which is
    the K-fold over-count. The correct value is the last call's prompt
    (= 10800).
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _Sentinel:
        pass

    def _message_start(usage: dict[str, int]) -> SDKStreamEvent:
        # One ``message_start`` opens one API call and carries that call's
        # prompt-side usage. Two of them model a two-call (one tool-loop)
        # turn; the executor must keep only the last for context.
        return SDKStreamEvent(
            uuid="u",
            session_id="s1",
            event={"type": "message_start", "message": {"usage": usage}},
        )

    # Call 1 (cold-ish): non-cached input 300 + 10000 read from cache.
    first_call = _message_start(
        {"input_tokens": 300, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 0}
    )
    # Call 2 (final, after the tool result is appended): the conversation
    # grew, so this prompt is the real context = 500 + 10300 = 10800.
    second_call = _message_start(
        {"input_tokens": 500, "cache_read_input_tokens": 10300, "cache_creation_input_tokens": 0}
    )
    # ResultMessage carries the CUMULATIVE sum across both calls:
    # input 800, cache_read 20300, output 250.
    cumulative_result = SDKResultMessage(
        subtype="result",
        session_id="s1",
        result="done",
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=2,
        usage={
            "input_tokens": 800,
            "output_tokens": 250,
            "cache_read_input_tokens": 20300,
            "cache_creation_input_tokens": 0,
        },
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [first_call, second_call, cumulative_result]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor()
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    turn = next(e for e in events if isinstance(e, TurnComplete))
    assert turn.usage is not None, "TurnComplete.usage is None on a multi-call turn."

    # context_tokens = LAST call's prompt (500 + 0 + 10300), NOT the
    # cumulative sum (800 + 20300 = 21100). This is the whole point of the
    # fix: a tool-using turn must not inflate the context ring.
    assert turn.usage["context_tokens"] == 10800, (
        f"context_tokens {turn.usage.get('context_tokens')} != 10800 — must be the "
        "LAST message_start call's prompt (input+cache_creation+cache_read), not the "
        "cumulative ResultMessage sum (21100). Using the cumulative value over-counts "
        "context K-fold on a K-call turn."
    )
    assert turn.usage["context_tokens"] != 21100, (
        "context_tokens equals the cumulative over-count (21100) — the executor is "
        "summing prompt usage across tool-loop iterations instead of taking the last call."
    )

    # Billing totals still come from the cumulative ResultMessage.usage so
    # cost is charged for every call, not just the last one.
    assert turn.usage["input_tokens"] == 800, (
        f"input_tokens {turn.usage.get('input_tokens')} != 800 — billing input must "
        "stay the cumulative cross-call sum from ResultMessage.usage."
    )
    assert turn.usage["output_tokens"] == 250, (
        f"output_tokens {turn.usage.get('output_tokens')} != 250 — billing output must "
        "stay the cumulative sum from ResultMessage.usage."
    )
    assert turn.usage["total_tokens"] == 1050, (
        f"total_tokens {turn.usage.get('total_tokens')} != 1050 (800+250) — total must "
        "be the cumulative input + output for billing."
    )


def _scripted_usage_sdk(turn_scripts: list[list[object]]):
    """Real SDK message types whose client replays one script per turn."""
    from claude_agent_sdk import types as sdk_types

    class _FakeSDK(_sdk_types()):
        AssistantMessage = sdk_types.AssistantMessage
        UserMessage = sdk_types.UserMessage
        SystemMessage = sdk_types.SystemMessage
        StreamEvent = sdk_types.StreamEvent
        ResultMessage = sdk_types.ResultMessage
        ClaudeAgentOptions = sdk_types.ClaudeAgentOptions
        TextBlock = sdk_types.TextBlock
        ThinkingBlock = sdk_types.ThinkingBlock
        ToolUseBlock = sdk_types.ToolUseBlock
        ToolResultBlock = sdk_types.ToolResultBlock

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in turn_scripts.pop(0):
                    yield message

    return _FakeSDK


def _sdk_result(usage: dict[str, int], num_turns: int):
    from claude_agent_sdk.types import ResultMessage

    return ResultMessage(
        subtype="result",
        session_id="s1",
        result="done",
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=num_turns,
        usage=usage,
    )


async def _run_usage_turns(turn_scripts: list[list[object]]) -> list[dict]:
    """Drive the real executor through each scripted turn; return each turn's usage."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor()
    usages = []
    with patch(
        "omnigent.inner.claude_sdk_executor._ensure_sdk",
        return_value=_scripted_usage_sdk(turn_scripts),
    ):
        while turn_scripts:
            events = [
                event
                async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "")
            ]
            turn = next(event for event in events if isinstance(event, TurnComplete))
            assert turn.usage is not None
            usages.append(turn.usage)
    await executor.close()
    return usages


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_context_tokens_measure_last_main_call_with_subagent_traffic(
    streaming: bool,
) -> None:
    """Context is the last main-session call's prompt plus reply; billing sums every call.

    The turn reads a file, delegates to a subagent, and replies. Subagent calls
    (``parent_tool_use_id`` set) arrive mid-turn and again after the final main
    call, as a background agent's would; neither may move the parent's meter.
    """
    from claude_agent_sdk.types import (
        AssistantMessage,
        StreamEvent,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    first_call = {
        "input_tokens": 300,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": 10000,
        "output_tokens": 40,
    }
    final_call = {
        "input_tokens": 500,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 10540,
        "output_tokens": 60,
    }
    subagent_call = {"input_tokens": 90000, "output_tokens": 900}
    turn_total = {
        "input_tokens": 800,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": 20540,
        "output_tokens": 100,
    }

    def call(blocks, usage, parent=None):
        messages: list[object] = []
        if streaming:
            # The prompt arrives first; the reply's size only in message_delta.
            prompt = {**usage, "output_tokens": 1}
            messages += [
                StreamEvent(
                    uuid="u",
                    session_id="s1",
                    event={"type": "message_start", "message": {"usage": prompt}},
                    parent_tool_use_id=parent,
                ),
                StreamEvent(
                    uuid="u",
                    session_id="s1",
                    event={
                        "type": "message_delta",
                        "usage": {"output_tokens": usage["output_tokens"]},
                    },
                    parent_tool_use_id=parent,
                ),
            ]
            # A streamed AssistantMessage carries the stale message_start usage.
            usage = prompt
        messages.append(
            AssistantMessage(
                content=blocks, model="claude-sonnet-4", parent_tool_use_id=parent, usage=usage
            )
        )
        return messages

    script = [
        *call([ToolUseBlock(id="toolu_read", name="Read", input={})], first_call),
        UserMessage(content=[ToolResultBlock(tool_use_id="toolu_read", content="x")]),
        *call([TextBlock(text="sub")], subagent_call, parent="toolu_task"),
        *call([TextBlock(text="done")], final_call),
        *call([TextBlock(text="late")], subagent_call, parent="toolu_task"),
        _sdk_result(turn_total, num_turns=2),
    ]

    [usage] = await _run_usage_turns([script])

    # 500 + 0 + 10540 + 60: the final main call's prompt and reply, not the
    # turn total (21540 + 100) and not a subagent's call.
    assert usage["context_tokens"] == 11100
    assert usage["input_tokens"] == 800
    assert usage["output_tokens"] == 100
    assert usage["total_tokens"] == 900
    assert usage["cache_read_input_tokens"] == 20540
    assert usage["cache_creation_input_tokens"] == 200


@pytest.mark.asyncio
async def test_context_tokens_not_measured_from_multi_call_turn_total() -> None:
    """A provider that reports only a multi-call turn total measures no context.

    A one-call turn's total is that call, so it measures the window. A later
    multi-call turn without per-call usage keeps that reading until compaction
    makes it stale; after that it reports no ``context_tokens`` until a call
    made after compaction measures the window again.
    """
    from claude_agent_sdk.types import AssistantMessage, StreamEvent, SystemMessage, TextBlock

    def reply():
        return AssistantMessage(content=[TextBlock(text="ok")], model="claude-sonnet-4")

    single_call_total = {"input_tokens": 500, "cache_read_input_tokens": 50, "output_tokens": 200}
    multi_call_total = {
        "input_tokens": 3000,
        "cache_read_input_tokens": 30000,
        "output_tokens": 400,
    }
    pre_compaction_call = StreamEvent(
        uuid="u",
        session_id="s1",
        event={"type": "message_start", "message": {"usage": {"input_tokens": 150000}}},
    )

    post_compaction_call = [
        StreamEvent(
            uuid="u",
            session_id="s1",
            event={"type": "message_start", "message": {"usage": {"input_tokens": 9000}}},
        ),
        StreamEvent(
            uuid="u",
            session_id="s1",
            event={"type": "message_delta", "usage": {"output_tokens": 30}},
        ),
    ]

    measured, carried, compacted, after_compaction, remeasured = await _run_usage_turns(
        [
            [reply(), _sdk_result(single_call_total, num_turns=1)],
            [reply(), reply(), _sdk_result(multi_call_total, num_turns=3)],
            [
                pre_compaction_call,
                SystemMessage(subtype="compact_boundary", data={}),
                reply(),
                _sdk_result(multi_call_total, num_turns=2),
            ],
            [reply(), reply(), _sdk_result(multi_call_total, num_turns=3)],
            [
                pre_compaction_call,
                SystemMessage(subtype="compact_boundary", data={}),
                *post_compaction_call,
                reply(),
                _sdk_result(multi_call_total, num_turns=2),
            ],
        ]
    )
    assert measured["context_tokens"] == 750
    assert carried["context_tokens"] == 750
    assert carried["input_tokens"] == 3000
    assert carried["output_tokens"] == 400
    assert carried["total_tokens"] == 3400
    assert "context_tokens" not in compacted
    assert "context_tokens" not in after_compaction
    assert after_compaction["total_tokens"] == 3400
    # A call made after compaction measures the window again.
    assert remeasured["context_tokens"] == 9030


@pytest.mark.asyncio
async def test_context_tokens_emitted_when_turn_ends_without_result_message() -> None:
    """A turn that never reaches ``ResultMessage`` still reports ``context_tokens``.

    ``context_tokens`` (context-window fill) is normally assembled in the
    ``ResultMessage`` branch at successful completion. But a turn can end the
    stream without a ``ResultMessage`` — the CLI can close the stream early,
    or the turn can be cut short before its final usage is reported. Before
    this fix the executor yielded ``TurnComplete(usage=None)`` in that case,
    so the occupancy meter froze at the previous successful turn's value and
    showed a misleadingly low fill exactly when a session was in trouble
    (#1533).

    The per-call prompt size is already observed mid-turn from each
    ``message_start`` event, so when no ``ResultMessage`` arrives the executor
    must fall back to that observed usage and still emit ``context_tokens``.

    Regression guard: pre-fix ``turn.usage`` is ``None`` here because the
    stream carries only a ``message_start`` and then stops.
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _Sentinel:
        pass

    # The turn opens one API call (carrying its prompt usage) and then the
    # stream simply ends — no ResultMessage, mirroring an early CLI stream
    # close or a turn cut short before final usage is reported.
    message_start = SDKStreamEvent(
        uuid="u1",
        session_id="s1",
        event={
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 400,
                    "cache_read_input_tokens": 9000,
                    "cache_creation_input_tokens": 100,
                }
            },
        },
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [message_start]  # note: no ResultMessage

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor()
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    turn = next(e for e in events if isinstance(e, TurnComplete))
    assert turn.usage is not None, (
        "TurnComplete.usage is None on a turn that ended without a ResultMessage — "
        "the observed message_start prompt usage was discarded, so the occupancy "
        "meter freezes at the last successful turn's value (#1533)."
    )

    # context_tokens = the observed prompt = input + cache_creation + cache_read
    # (400 + 100 + 9000), so a failed/early-ending turn still refreshes fill.
    assert turn.usage["context_tokens"] == 9500, (
        f"context_tokens {turn.usage.get('context_tokens')} != 9500 (400+100+9000) — "
        "an incomplete turn must report context_tokens from the last observed "
        "message_start prompt so the occupancy meter does not freeze."
    )
    # output_tokens is unknown on an incomplete turn, so it is reported as 0
    # rather than guessed; the meaningful field here is context_tokens.
    assert turn.usage["output_tokens"] == 0, (
        f"output_tokens {turn.usage.get('output_tokens')} != 0 — output is unknown "
        "on an incomplete turn and must not be fabricated."
    )
    assert "model" in turn.usage, (
        "TurnComplete.usage is missing the 'model' key on the incomplete-turn path."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("synthetic_error", [False, True])
@pytest.mark.parametrize("observed", [True, False])
async def test_assistant_message_model_flows_to_turn_usage(
    synthetic_error: bool,
    observed: bool,
) -> None:
    """The SDK's assistant-message model is forwarded in ``TurnComplete.usage``.

    When the agent spec pins no model (a delegating supervisor on the gateway),
    the resolved config model is ``None`` — but the Claude SDK reports the
    concrete model on each ``AssistantMessage``. The executor captures it and
    forwards it as ``usage["model"]`` so the server cost path can price the
    turn. A regression here leaves cost unpriced ("—") for every unpinned
    claude-sdk agent (the debbie/debby supervisors).
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _AsstMsg:
        """Minimal stand-in for the SDK AssistantMessage (carries model)."""

        def __init__(self, content: list[object], model: str) -> None:
            self.content = content
            self.model = model

    assistant = _AsstMsg(content=[], model="claude-opus-4-8")
    sdk_result = SDKResultMessage(
        subtype="result",
        session_id="s1",
        result="hi",
        total_cost_usd=0.0,
        duration_ms=1,
        duration_api_ms=1,
        is_error=synthetic_error,
        num_turns=1,
        usage={"input_tokens": 100, "output_tokens": 50},
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _AsstMsg
        UserMessage = type("_U", (), {})
        SystemMessage = type("_S", (), {})
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [assistant] if observed else []
        if synthetic_error:
            messages.append(_AsstMsg(content=[], model="<synthetic>"))
        messages.append(sdk_result)

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):  # type: ignore[no-untyped-def]
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor(model=None if observed else "configured-model")
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    terminal_type = ExecutorError if synthetic_error else TurnComplete
    turn = next(e for e in events if isinstance(e, terminal_type))
    assert turn.usage is not None
    # Synthetic errors preserve the last real report, or the configured fallback.
    expected_model = "claude-opus-4-8" if observed else "configured-model"
    assert turn.usage["model"] == expected_model


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_result_message_usage_none_yields_turn_complete_without_usage() -> None:
    """When ``ResultMessage.usage`` is ``None``, ``TurnComplete.usage`` is ``None``.

    The executor must not synthesize fake usage when the SDK doesn't report it
    (e.g. Databricks gateway not returning usage). ``None`` usage causes the
    REPL to fall back to its local ``count_tokens()`` estimate, which is correct
    behaviour — no invented numbers should appear in the context ring.

    Regression guard: if the usage-capture code unconditionally sets
    ``turn_usage = {}`` (or any non-None dict), the REPL would display
    ``0 / 200k (0%)`` instead of triggering the local estimate.
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    class _Sentinel:
        pass

    sdk_result = SDKResultMessage(
        subtype="result",
        session_id="s1",
        result="Hello",
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=1,
        usage=None,  # SDK didn't report usage
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [sdk_result]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor()
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    turn = next(e for e in events if isinstance(e, TurnComplete))

    # usage=None triggers the REPL's local count_tokens() fallback,
    # which is the right behaviour when the SDK doesn't report usage.
    # A non-None empty dict {} would short-circuit the fallback with 0 tokens.
    assert turn.usage is None, (
        f"TurnComplete.usage should be None when ResultMessage.usage is None, "
        f"got {turn.usage!r}. An empty dict would display 0 tokens in the ring."
    )


# ---------------------------------------------------------------------------
# Tests: pre-execution TOOL_CALL policy gate (can_use_tool)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action,approval,denied",
    [
        ("POLICY_ACTION_ALLOW", None, False),
        ("POLICY_ACTION_UNSPECIFIED", None, False),
        ("POLICY_ACTION_DENY", None, True),
        ("POLICY_ACTION_ASK", True, False),
        ("POLICY_ACTION_ASK", False, True),
        ("POLICY_ACTION_ASK", None, True),
        ("unexpected", None, True),
    ],
)
async def test_bash_policy_hook_enforces_guardrails_in_bypass_mode(
    action, approval, denied
) -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode="bypassPermissions")
    executor._policy_evaluator = AsyncMock(
        return_value=SimpleNamespace(action=action, reason="shell policy")
    )
    elicit = AsyncMock(return_value=approval)
    if approval is not None:
        executor._elicitation_handler = elicit
    skill_hook = sdk.HookMatcher(matcher="Skill", hooks=[])
    options = sdk.ClaudeAgentOptions(hooks={"PreToolUse": [skill_hook]})
    executor._install_bash_policy_hook(sdk, options)
    assert options.hooks["PreToolUse"][0] is skill_hook
    bash_hook = options.hooks["PreToolUse"][-1]
    assert bash_hook.matcher == "Bash"
    assert bash_hook.timeout == executor._ASK_QUESTION_HOOK_TIMEOUT_S

    arguments = {"command": "printf permitted"}
    # Invoke the hook without can_use_tool: bypass may never request permission.
    output = await bash_hook.hooks[0]({"tool_input": arguments}, "bash-call", {})

    executor._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL", {"name": "Bash", "arguments": arguments}
    )
    if denied:
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert output["hookSpecificOutput"]["permissionDecisionReason"]
    else:
        # An allow decision here would override Claude's own permission gate.
        assert output == {}
    if action == "POLICY_ACTION_ASK" and approval is not None:
        elicit.assert_awaited_once_with("Bash", arguments)
    else:
        elicit.assert_not_awaited()


@pytest.mark.parametrize("permission_mode", ["auto", "bypassPermissions", "default"])
@pytest.mark.parametrize(
    "policy_action,approved",
    [("POLICY_ACTION_ALLOW", True), ("POLICY_ACTION_ALLOW", False), ("POLICY_ACTION_ASK", True)],
)
async def test_bash_policy_hook_preserves_permission_callback_without_double_evaluation(
    permission_mode, policy_action, approved
) -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode=permission_mode)
    executor._policy_evaluator = AsyncMock(
        return_value=SimpleNamespace(action=policy_action, reason="shell policy")
    )
    executor._elicitation_handler = AsyncMock(return_value=approved)
    options = sdk.ClaudeAgentOptions(can_use_tool=executor._can_use_tool_gate)
    executor._install_bash_policy_hook(sdk, options)
    arguments = {"command": "printf permitted"}
    output = await options.hooks["PreToolUse"][0].hooks[0](
        {"tool_input": arguments}, "bash-call", {}
    )
    assert output == {}

    # Only simulate this callback when Claude asks, after PreToolUse has run.
    result = await options.can_use_tool(
        "Bash", arguments, SimpleNamespace(tool_use_id="bash-call")
    )
    assert result.behavior == (
        "allow" if approved or permission_mode == "bypassPermissions" else "deny"
    )
    executor._policy_evaluator.assert_awaited_once()
    if permission_mode == "bypassPermissions" and policy_action != "POLICY_ACTION_ASK":
        executor._elicitation_handler.assert_not_awaited()
    else:
        executor._elicitation_handler.assert_awaited_once_with("Bash", arguments)

    # Other tools retain the original gate, including the Omnigent dispatch exemption.
    await options.can_use_tool("mcp__omnigent__sys_ping", {}, None)
    executor._policy_evaluator.assert_awaited_once()
    await options.can_use_tool("mcp__example__write", {}, None)
    assert executor._policy_evaluator.await_args.args == (
        "PHASE_TOOL_CALL",
        {"name": "mcp__example__write", "arguments": {}},
    )
    executor._policy_evaluator.return_value = SimpleNamespace(
        action="POLICY_ACTION_DENY", reason="connector writes blocked"
    )
    executor._elicitation_handler.reset_mock()
    denied = await options.can_use_tool("mcp__example__write", {}, None)
    assert denied.behavior == "deny"
    assert denied.message == "connector writes blocked"
    executor._elicitation_handler.assert_not_awaited()


@pytest.mark.parametrize("permission_mode", ["auto", "default"])
@pytest.mark.parametrize(
    "mismatch", ["call-id", "arguments", "replayed", "missing-id", "agent-id", "reused-id"]
)
async def test_bash_ask_consent_only_approves_the_exact_invocation(
    permission_mode, mismatch
) -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode=permission_mode)
    executor._policy_evaluator = AsyncMock(
        return_value=SimpleNamespace(action="POLICY_ACTION_ASK", reason="shell policy")
    )
    executor._elicitation_handler = AsyncMock(side_effect=[True, False])
    options = sdk.ClaudeAgentOptions(can_use_tool=executor._can_use_tool_gate)
    executor._install_bash_policy_hook(sdk, options)
    arguments = {"command": "printf permitted"}
    tool_use_id = None if mismatch == "missing-id" else "bash-call"
    output = await options.hooks["PreToolUse"][0].hooks[0](
        {"tool_input": arguments, "agent_id": "agent-a"}, tool_use_id, {}
    )
    assert output == {}
    context = SimpleNamespace(
        tool_use_id="other-call" if mismatch == "call-id" else "bash-call",
        agent_id="agent-b" if mismatch == "agent-id" else "agent-a",
    )
    if mismatch in ("agent-id", "reused-id"):
        executor._policy_evaluator.return_value = SimpleNamespace(action="POLICY_ACTION_ALLOW")
        # Interleave another agent's same ID, or reuse an unused approval in a later message.
        output = await options.hooks["PreToolUse"][0].hooks[0](
            {"tool_input": arguments, "agent_id": context.agent_id}, "bash-call", {}
        )
        assert output == {}
    if mismatch == "replayed":
        approved = await options.can_use_tool("Bash", arguments, context)
        assert approved.behavior == "allow"
    if mismatch == "arguments":
        arguments = {"command": "printf changed"}
    result = await options.can_use_tool("Bash", arguments, context)
    assert result.behavior == "deny"
    assert executor._elicitation_handler.await_count == 2
    assert executor._policy_evaluator.await_count == 2
    if mismatch == "agent-id":
        # Agent B's hook must not discard agent A's pending approval or evaluation.
        approved = await options.can_use_tool(
            "Bash", arguments, SimpleNamespace(tool_use_id="bash-call", agent_id="agent-a")
        )
        assert approved.behavior == "allow"
        assert executor._elicitation_handler.await_count == 2
        assert executor._policy_evaluator.await_count == 2


@pytest.mark.parametrize("permission_mode", ["auto", "bypassPermissions"])
@pytest.mark.parametrize("changed_input", [True, False], ids=["rewritten-input", "missing-hook"])
async def test_bash_permission_callback_rechecks_policy_without_exact_hook_evaluation(
    permission_mode, changed_input
) -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode=permission_mode)
    executor._policy_evaluator = AsyncMock(
        return_value=SimpleNamespace(action="POLICY_ACTION_ALLOW")
    )
    executor._elicitation_handler = AsyncMock(return_value=True)
    options = sdk.ClaudeAgentOptions(can_use_tool=executor._can_use_tool_gate)
    executor._install_bash_policy_hook(sdk, options)
    if changed_input:
        output = await options.hooks["PreToolUse"][0].hooks[0](
            {"tool_input": {"command": "printf permitted"}, "agent_id": "agent-a"}, "bash-call", {}
        )
        assert output == {}
    executor._policy_evaluator.return_value = SimpleNamespace(
        action="POLICY_ACTION_DENY", reason="rewritten shell blocked"
    )
    arguments = {"command": "printf changed"}
    result = await options.can_use_tool(
        "Bash", arguments, SimpleNamespace(tool_use_id="bash-call", agent_id="agent-a")
    )
    assert result.behavior == "deny"
    assert result.message == "rewritten shell blocked"
    assert executor._policy_evaluator.await_args.args == (
        "PHASE_TOOL_CALL",
        {"name": "Bash", "arguments": arguments},
    )
    assert executor._policy_evaluator.await_count == (2 if changed_input else 1)
    executor._elicitation_handler.assert_not_awaited()


@pytest.mark.parametrize("failure", ["payload", "arguments", "policy", "elicitation"])
async def test_bash_policy_hook_fails_closed(failure) -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode="bypassPermissions")
    executor._policy_evaluator = AsyncMock(
        return_value=SimpleNamespace(action="POLICY_ACTION_ASK", reason="shell policy"),
        side_effect=RuntimeError("policy unavailable") if failure == "policy" else None,
    )
    executor._elicitation_handler = AsyncMock(side_effect=RuntimeError("approval unavailable"))
    options = sdk.ClaudeAgentOptions()
    executor._install_bash_policy_hook(sdk, options)
    payload = (
        "invalid" if failure == "payload" else {"tool_input": [] if failure == "arguments" else {}}
    )
    output = await options.hooks["PreToolUse"][0].hooks[0](payload, None, {})
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    if failure in ("payload", "arguments"):
        executor._policy_evaluator.assert_not_awaited()


def test_native_bash_requires_hook_support() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor()
    with pytest.raises(RuntimeError, match="Native Bash requires SDK PreToolUse hook support"):
        executor._install_bash_policy_hook(SimpleNamespace(), SimpleNamespace())


class TestToolCallPolicyGate(unittest.TestCase):
    """The ``can_use_tool`` gate that enforces TOOL_CALL policy on
    connector-native MCP tools (``mcp__github__*`` etc.) before they run.
    """

    def _make_executor(self, permission_mode="bypassPermissions"):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        return ClaudeSDKExecutor(permission_mode=permission_mode)

    @staticmethod
    def _verdict(action, reason=None):
        from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

        return PolicyVerdictPayload(action=action, reason=reason)

    @staticmethod
    def _perm_ctx():
        return SimpleNamespace(tool_use_id="tu_1", agent_id=None, suggestions=[])

    def test_connector_native_tool_triggers_tool_call_eval(self):
        """A connector-native tool name drives a PHASE_TOOL_CALL evaluation
        with the SDK-native tool name and arguments."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor()
            evaluator = AsyncMock(return_value=self._verdict("POLICY_ACTION_ALLOW"))
            executor._policy_evaluator = evaluator

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug", "body": "x"},
                self._perm_ctx(),
            )

            evaluator.assert_awaited_once()
            phase, data = evaluator.await_args.args
            self.assertEqual(phase, "PHASE_TOOL_CALL")
            self.assertEqual(
                data,
                {
                    "name": "mcp__github__issue_write",
                    "arguments": {"title": "bug", "body": "x"},
                },
            )
            self.assertIsInstance(result, PermissionResultAllow)

        _run(_t())

    def test_deny_verdict_blocks_execution(self):
        """A DENY verdict returns PermissionResultDeny carrying the
        policy's reason and never reaches the elicitation handler."""
        from claude_agent_sdk import PermissionResultDeny

        async def _t():
            executor = self._make_executor(permission_mode="default")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_DENY", reason="no writes to github")
            )
            elicit = AsyncMock(return_value=True)
            executor._elicitation_handler = elicit

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultDeny)
            self.assertEqual(result.message, "no writes to github")
            # DENY short-circuits — no human prompt.
            elicit.assert_not_awaited()

        _run(_t())

    def test_ask_verdict_prompts_even_under_bypass(self):
        """A raw ASK verdict is supported by routing to Omnigent
        elicitation, even under bypassPermissions."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ASK", reason="approval required")
            )
            elicit = AsyncMock(return_value=True)
            executor._elicitation_handler = elicit

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultAllow)
            elicit.assert_awaited_once_with("mcp__github__issue_write", {"title": "bug"})

        _run(_t())

    def test_ask_verdict_denies_when_user_declines(self):
        """A declined raw ASK blocks execution with the policy reason."""
        from claude_agent_sdk import PermissionResultDeny

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ASK", reason="approval required")
            )
            executor._elicitation_handler = AsyncMock(return_value=False)

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultDeny)
            self.assertEqual(result.message, "approval required")

        _run(_t())

    def test_ask_verdict_without_elicitation_handler_fails_closed(self):
        """If raw ASK reaches the callback but no handler is available,
        the tool must not run."""
        from claude_agent_sdk import PermissionResultDeny

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ASK", reason="approval required")
            )

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultDeny)
            self.assertEqual(result.message, "approval required")

        _run(_t())

    def test_unspecified_verdict_falls_through(self):
        """UNSPECIFIED is a proto no-op verdict and should behave like no match."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_UNSPECIFIED")
            )

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_read",
                {"number": 1},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultAllow)

        _run(_t())

    def test_unexpected_verdict_fails_closed(self):
        """Unknown policy actions should not silently allow a tool call."""
        from claude_agent_sdk import PermissionResultDeny

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(return_value=self._verdict("BOGUS"))

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_write",
                {"title": "bug"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultDeny)
            self.assertIn("Unexpected Omnigent TOOL_CALL policy verdict", result.message)

        _run(_t())

    def test_allow_verdict_no_human_prompt_under_bypass(self):
        """ALLOW under bypassPermissions allows the call with no human
        prompt, preserving bypass ergonomics."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ALLOW")
            )
            elicit = AsyncMock(return_value=True)
            executor._elicitation_handler = elicit

            result = await executor._can_use_tool_gate(
                "mcp__github__issue_read",
                {"number": 1},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultAllow)
            elicit.assert_not_awaited()

        _run(_t())

    def test_no_policy_evaluator_no_match_allows_silently(self):
        """With no policy evaluator wired (default ALLOW), the gate allows
        with no evaluation and no human prompt under bypassPermissions."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            # No _policy_evaluator set, no elicitation handler.
            result = await executor._can_use_tool_gate(
                "mcp__atlassian__createJiraIssue",
                {"summary": "x"},
                self._perm_ctx(),
            )
            self.assertIsInstance(result, PermissionResultAllow)

        _run(_t())

    def test_omnigent_own_tool_skips_evaluation(self):
        """``mcp__omnigent__*`` tools are already TOOL_CALL-gated server-side
        via the dispatch bridge / ProxyMcpManager, so the gate must NOT
        evaluate them again (avoids double-evaluation)."""
        from claude_agent_sdk import PermissionResultAllow

        async def _t():
            executor = self._make_executor(permission_mode="bypassPermissions")
            evaluator = AsyncMock(return_value=self._verdict("POLICY_ACTION_ALLOW"))
            executor._policy_evaluator = evaluator

            result = await executor._can_use_tool_gate(
                "mcp__omnigent__sys_os_read",
                {"path": "/tmp/x"},
                self._perm_ctx(),
            )

            self.assertIsInstance(result, PermissionResultAllow)
            evaluator.assert_not_awaited()

        _run(_t())

    def test_non_bypass_runs_elicitation_after_policy_allow(self):
        """In a non-bypass mode, a policy ALLOW falls through to the
        human-consent elicitation gate (pre-existing behavior)."""
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        async def _t():
            executor = self._make_executor(permission_mode="default")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ALLOW")
            )

            # Human approves.
            executor._elicitation_handler = AsyncMock(return_value=True)
            approved = await executor._can_use_tool_gate(
                "mcp__github__issue_read", {}, self._perm_ctx()
            )
            self.assertIsInstance(approved, PermissionResultAllow)

            # Human denies.
            executor._elicitation_handler = AsyncMock(return_value=False)
            denied = await executor._can_use_tool_gate(
                "mcp__github__issue_read", {}, self._perm_ctx()
            )
            self.assertIsInstance(denied, PermissionResultDeny)

        _run(_t())

    def test_gate_installed_under_bypass_permissions(self):
        """run_turn installs the can_use_tool gate even under
        bypassPermissions when a policy evaluator is wired — the
        regression this feature fixes."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor(permission_mode="bypassPermissions")
            executor._policy_evaluator = AsyncMock(
                return_value=self._verdict("POLICY_ACTION_ALLOW")
            )

            captured = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["can_use_tool"] = options.can_use_tool
                raise RuntimeError("stop after options build")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            # Bound-method identity differs per access; compare equality.
            self.assertEqual(captured["can_use_tool"], executor._can_use_tool_gate)
            self.assertIsNotNone(captured["can_use_tool"])

        _run(_t())

    def test_gate_not_installed_without_evaluator_or_handler(self):
        """With neither a policy evaluator nor an elicitation handler, no
        can_use_tool callback is installed (unchanged baseline)."""
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        async def _t():
            executor = ClaudeSDKExecutor(permission_mode="bypassPermissions")
            captured = {}

            async def fake_get_or_create_client(sdk, *, session_key, options, model):
                captured["can_use_tool"] = options.can_use_tool
                raise RuntimeError("stop after options build")

            with patch.object(
                executor,
                "_get_or_create_client_state",
                side_effect=fake_get_or_create_client,
            ):
                with self.assertRaises(RuntimeError):
                    async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        pass

            self.assertIsNone(captured["can_use_tool"])

        _run(_t())


# ---------------------------------------------------------------------------
# Tests: compaction checkpoints from the CLI stream
# ---------------------------------------------------------------------------


@pytest.fixture
def compaction_stream(monkeypatch: pytest.MonkeyPatch):
    """Script raw CLI responses while retaining the real transport tap and SDK parser."""
    import claude_agent_sdk as real_sdk
    from claude_agent_sdk._internal.message_parser import parse_message
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    def configure(turns):
        responses = iter(turns)
        prompts = []

        async def raw_messages(self):
            for frame in next(responses):
                if isinstance(frame, Exception):
                    raise frame
                yield {"parent_tool_use_id": None, **frame}
            yield {
                "type": "result",
                "subtype": "success",
                "session_id": "c9a2d66b-163e-488d-b311-14f29fb157eb",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 0,
                "total_cost_usd": 0.0,
                "usage": {},
            }

        class _FakeSDK(_sdk_types()):
            AssistantMessage = real_sdk.AssistantMessage
            UserMessage = real_sdk.UserMessage
            SystemMessage = real_sdk.SystemMessage
            ResultMessage = real_sdk.ResultMessage
            TextBlock = real_sdk.TextBlock
            ThinkingBlock = real_sdk.ThinkingBlock
            ToolUseBlock = real_sdk.ToolUseBlock
            ToolResultBlock = real_sdk.ToolResultBlock

            class ClaudeSDKClient(_SDKClient):
                async def query(self, prompt, session_id="default"):
                    prompts.append(
                        prompt if isinstance(prompt, str) else [item async for item in prompt]
                    )

                async def receive_response(self):
                    async for frame in self.transport.read_messages():
                        yield parse_message(frame)

        monkeypatch.setattr(SubprocessCLITransport, "read_messages", raw_messages)
        monkeypatch.setattr("omnigent.inner.claude_sdk_executor._ensure_sdk", lambda: _FakeSDK)
        return ClaudeSDKExecutor(), prompts

    return configure


@pytest.mark.parametrize("trigger", ["manual", "auto"])
@pytest.mark.parametrize("stream_failure", [False, True])
def test_compaction_stream_exports_checkpoint_without_disk(
    trigger: str, stream_failure: bool, compaction_stream
) -> None:
    """A completed compaction survives a client rebuild and subsequent stream errors."""
    from omnigent.inner.executor import CompactionComplete, CompactionStarted

    tool_use = {"type": "tool_use", "id": "call-1", "name": "Read", "input": {"path": "x"}}
    tool_result = {"type": "tool_result", "tool_use_id": "call-1", "content": "file content"}
    summary = "The user is investigating a file."
    compacted_turn = [
        {"type": "system", "subtype": "status", "status": "compacting"},
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "compact_metadata": {
                "trigger": trigger,
                "post_tokens": 123,
                "preserved_messages": {"anchor_uuid": "summary", "uuids": ["call", "result"]},
            },
        },
        {"type": "user", "uuid": "summary", "isSynthetic": True, "message": {"content": summary}},
    ]
    if trigger == "auto":
        compacted_turn = compacted_turn[1:]
    if stream_failure:
        compacted_turn.append(RuntimeError("context refilled after compaction"))
    executor, prompts = compaction_stream(
        [
            [
                {"type": "user", "uuid": "old", "message": {"content": "old verbose history"}},
                {
                    "type": "assistant",
                    "uuid": "call",
                    "message": {"content": [tool_use], "model": "test"},
                },
                {"type": "user", "uuid": "result", "message": {"content": [tool_result]}},
            ],
            compacted_turn,
            [],
            [],
        ]
    )

    async def _t():
        with patch(
            "claude_agent_sdk.get_session_messages", side_effect=AssertionError("disk read")
        ):
            inputs = [{"role": "user", "content": "continue", "session_id": "s1"}]
            first = [event async for event in executor.run_turn(inputs, [], "")]
            assert not any(isinstance(event, CompactionComplete) for event in first)
            original_client = executor._clients["s1"]
            events = [event async for event in executor.run_turn(inputs, [], "")]
            started = [event for event in events if isinstance(event, CompactionStarted)]
            completed = [event for event in events if isinstance(event, CompactionComplete)]
            assert len(started) == len(completed) == 1
            assert events.index(started[0]) < events.index(completed[0]) < len(events) - 1
            assert isinstance(events[-1], ExecutorError if stream_failure else TurnComplete)
            assert completed[0].token_count == 123
            assert completed[0].compacted_messages == [
                {"type": "message", "role": "user", "content": summary},
                {"type": "message", "role": "assistant", "content": [tool_use]},
                {"type": "message", "role": "user", "content": [tool_result]},
            ]
            if not stream_failure:
                subsequent = [event async for event in executor.run_turn(inputs, [], "")]
                assert not any(isinstance(event, CompactionComplete) for event in subsequent)
            await executor.close_session("s1")
            rebuilt = [
                event
                async for event in executor.run_turn(
                    completed[0].compacted_messages + inputs, [], ""
                )
            ]
            assert isinstance(rebuilt[-1], TurnComplete)
            assert not any(isinstance(event, CompactionComplete) for event in rebuilt)
            assert executor._clients["s1"] is not original_client
            replay = json.dumps(prompts[-1])
            assert summary in replay
            assert "file content" in replay
            assert "old verbose history" not in replay
            await executor.close()

    _run(_t())


@pytest.mark.parametrize("stream_failure", [False, True])
def test_incomplete_compaction_stream_preserves_server_history(
    stream_failure: bool, compaction_stream
) -> None:
    from omnigent.inner.executor import CompactionComplete, CompactionStarted

    frames = [
        {"type": "system", "subtype": "status", "status": "compacting"},
        {"type": "system", "subtype": "compact_boundary", "uuid": "incomplete"},
    ]
    if stream_failure:
        frames.append(RuntimeError("stream ended before summary"))
    executor, _ = compaction_stream([frames])

    async def _t():
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "continue", "session_id": "s1"}], [], ""
            )
        ]
        assert sum(isinstance(event, CompactionStarted) for event in events) == 1
        assert not any(isinstance(event, CompactionComplete) for event in events)
        assert isinstance(events[-1], ExecutorError if stream_failure else TurnComplete)
        await executor.close()

    _run(_t())


def test_find_system_claude_delegates_to_shared_resolver(monkeypatch) -> None:
    """``_find_system_claude`` resolves claude via the shared resolver with the
    OMNIGENT_CLAUDE_PATH override, so an nvm/npm-installed claude off the host
    daemon's frozen PATH is still found. (The resolver's PATH/override/fallback
    behavior is covered in tests/inner/test_proc_and_platform.py.)"""
    from omnigent.inner import claude_sdk_executor as cse

    captured = {}

    def fake_resolve(name, *, env_var=None):
        captured["name"] = name
        captured["env_var"] = env_var
        return "/opt/homebrew/bin/claude"

    monkeypatch.setattr(cse, "resolve_cli_binary", fake_resolve)
    assert cse._find_system_claude() == "/opt/homebrew/bin/claude"
    assert captured == {"name": "claude", "env_var": "OMNIGENT_CLAUDE_PATH"}


def test_claude_sdk_does_not_claim_live_message_queue() -> None:
    """ClaudeSDKExecutor must not advertise live message queue support.

    query() queues a new turn on stdin rather than injecting into the active
    turn, so returning True from enqueue_session_message caused a permanent
    one-turn-behind desync (issue #3472). The executor must return False from
    both methods so the adapter keeps the message buffered and delivers it as
    a continuation turn after the active turn ends.
    """
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor()
    assert executor.supports_live_message_queue() is False


@pytest.mark.asyncio
async def test_enqueue_session_message_returns_false_without_queuing() -> None:
    """enqueue_session_message must return False and never call query().

    Calling query() while a turn is active queues a new turn, not an
    in-turn injection, which produces the desync from issue #3472.
    """
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor()
    query_called = False

    class _FakeClient:
        async def query(self, *args, **kwargs):
            nonlocal query_called
            query_called = True

    # Inject a fake client state so the session key is known.
    executor._clients["s1"] = SimpleNamespace(client=_FakeClient())

    result = await executor.enqueue_session_message("s1", "hello")

    assert result is False
    assert not query_called, "query() must not be called during enqueue"


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_terminal_error_carries_observed_usage() -> None:
    """A terminal-error turn still reports the usage it observed mid-turn.

    A turn can fail AFTER the model call started — the stream dies and the
    CLI's retries are rejected (auth failure), or the ``ResultMessage``
    arrives with ``is_error=True``. The prompt size was already observed
    from ``message_start``, and discarding it froze the context-occupancy
    meter at the previous successful turn's value exactly when the session
    was in trouble.

    Regression guard: pre-fix the ``terminal_error`` path yielded
    ``ExecutorError`` with no usage, so nothing downstream could update
    the meter on a failed turn.
    """
    from unittest.mock import patch

    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import ExecutorError

    class _Sentinel:
        pass

    # The model call opens (message_start carries the prompt usage), then the
    # harness reports a terminal failure via ResultMessage(is_error=True).
    message_start = SDKStreamEvent(
        uuid="u1",
        session_id="s1",
        event={
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 400,
                    "cache_read_input_tokens": 99_000,
                    "cache_creation_input_tokens": 600,
                }
            },
        },
    )
    sdk_result = SDKResultMessage(
        subtype="success",
        session_id="s1",
        result="authentication failed",
        total_cost_usd=0.0,
        duration_ms=10,
        duration_api_ms=8,
        is_error=True,
        num_turns=1,
        usage=None,
    )

    class _FakeSDK(_sdk_types()):
        AssistantMessage = _Sentinel
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        messages = [message_start, sdk_result]

        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                for message in _FakeSDK.messages:
                    yield message

    executor = ClaudeSDKExecutor()
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=_FakeSDK):
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
            )
        ]

    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors, "Expected an ExecutorError for the terminal failure"
    assert errors[0].runtime_connection is not None
    assert errors[0].runtime_connection.harness == "claude-sdk"
    usage = errors[0].usage
    assert usage is not None, (
        "ExecutorError.usage is None — the observed message_start usage was "
        "discarded on the terminal-error path, so the context meter freezes."
    )
    # Window fill = input + cache_creation + cache_read from the last call.
    assert usage["context_tokens"] == 100_000
    # output_tokens is unknown on an incomplete turn — reported as 0.
    assert usage["output_tokens"] == 0


def _make_transport_with_process(returncode):
    """Fake ``SubprocessCLITransport`` whose child reports *returncode*."""

    class _Transport:
        def __init__(self):
            self._process = SimpleNamespace(
                returncode=returncode,
                pid=None,
                wait=AsyncMock(),
                terminate=Mock(),
                kill=Mock(),
            )
            self._stdout_stream = None
            self._stdin_stream = None
            self._stderr_stream = None
            self._stderr_task = None
            self._ready = returncode is None

    return _Transport()


# Fails the restored-history summarizer so a replay falls back to trimming.
_SUMMARIZER_DOWN = RuntimeError("summarizer unavailable")


def _make_recovery_fake_sdk(summaries=()):
    """Fake SDK whose clients record construction and prompts. Summarizer clients play
    *summaries* in order (see ``receive_response``); the rest reply ``"recovered"``.
    """
    from claude_agent_sdk.types import AssistantMessage as SDKAssistantMessage
    from claude_agent_sdk.types import (
        ClaudeAgentOptions as SDKClaudeAgentOptions,
    )
    from claude_agent_sdk.types import HookMatcher as SDKHookMatcher
    from claude_agent_sdk.types import ResultMessage as SDKResultMessage
    from claude_agent_sdk.types import StreamEvent as SDKStreamEvent
    from claude_agent_sdk.types import TextBlock as SDKTextBlock

    from omnigent.inner.claude_sdk_executor import _replay_summary_system_prompt

    class _Sentinel:
        pass

    scripted = list(summaries)
    summary_prompt = _replay_summary_system_prompt()
    sdk_result = SDKResultMessage(
        subtype="result",
        session_id="s1",
        result="recovered",
        total_cost_usd=0.0,
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=1,
        usage={"input_tokens": 10, "output_tokens": 5},
    )

    class _FakeSDK:
        AssistantMessage = SDKAssistantMessage
        TextBlock = SDKTextBlock
        UserMessage = _Sentinel
        SystemMessage = _Sentinel
        StreamEvent = SDKStreamEvent
        ResultMessage = SDKResultMessage
        ClaudeAgentOptions = SDKClaudeAgentOptions
        HookMatcher = SDKHookMatcher
        created_clients = []
        # Summarizer clients and the turns' own clients, each in creation order.
        summarizers = []
        turn_clients = []

        class ClaudeSDKClient:
            def __init__(self, options, transport=None):
                self.options = options
                self.prompts = []
                self._query = None
                self._transport = _make_transport_with_process(None)
                # Kept after a force close detaches the transport.
                self.process = self._transport._process
                summarizer = getattr(options, "system_prompt", None) == summary_prompt
                self.reply = scripted.pop(0) if summarizer and scripted else None
                self.disconnected = False
                _FakeSDK.created_clients.append(self)
                (_FakeSDK.summarizers if summarizer else _FakeSDK.turn_clients).append(self)

            async def connect(self):
                return None

            async def query(self, prompt, session_id="default"):
                self.prompts.append(prompt)

            async def receive_response(self):
                if isinstance(self.reply, BaseException):
                    raise self.reply
                if isinstance(self.reply, asyncio.Event):
                    await self.reply.wait()
                if isinstance(self.reply, str):
                    yield replace(sdk_result, result=self.reply)
                    return
                if isinstance(self.reply, list):
                    for item in self.reply:
                        if isinstance(item, BaseException):
                            raise item
                        if isinstance(item, asyncio.Event):
                            await item.wait()
                            continue
                        yield replace(sdk_result, result=item) if isinstance(item, str) else item
                    return
                if isinstance(self.reply, dict):
                    fields = dict(self.reply)
                    model = fields.pop("model", None)
                    if model is not None:
                        yield SDKAssistantMessage(content=[], model=model)
                    yield replace(sdk_result, **fields)
                    return
                yield sdk_result

            async def set_model(self, model):
                return None

            async def disconnect(self):
                self.disconnected = True

    return _FakeSDK


@pytest.mark.asyncio
async def test_terminated_cli_client_is_evicted_and_turn_recovers() -> None:
    """Rebuild a cached client after its CLI child exits."""
    from omnigent.inner.claude_sdk_executor import (
        ClaudeSDKExecutor,
        _ClaudeClientState,
    )

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor()

    dead_client = SimpleNamespace(
        _query=None,
        _transport=_make_transport_with_process(143),
        disconnect=AsyncMock(),
        query=AsyncMock(side_effect=AssertionError("dead client must not be queried")),
        set_model=AsyncMock(),
    )
    executor._clients["sess-1"] = _ClaudeClientState(client=dead_client, model=None)

    messages = [
        {"role": "user", "content": "first question", "session_id": "sess-1"},
        {"role": "assistant", "content": "first answer", "session_id": "sess-1"},
        {"role": "user", "content": "second question", "session_id": "sess-1"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [e async for e in executor.run_turn(messages, [], "")]

    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert not errors, f"Turn after a terminated CLI must recover, got: {errors}"
    assert any(isinstance(e, TurnComplete) for e in events)

    dead_client.query.assert_not_called()
    assert len(fake_sdk.created_clients) == 1
    fresh = fake_sdk.created_clients[0]
    assert executor._clients["sess-1"].client is fresh

    assert len(fresh.prompts) == 1
    prompt = fresh.prompts[0]
    assert isinstance(prompt, str)
    assert "first question" in prompt
    # The intervening assistant turn must be replayed too: the rebuilt client
    # has no session memory, so a user-only replay would drop its own answers.
    assert "first answer" in prompt
    assert "second question" in prompt

    assert "sess-1" not in executor._crashed_sessions


@pytest.mark.asyncio
async def test_live_cached_client_is_reused_between_turns() -> None:
    """Reuse a cached client while its CLI child is running."""
    from omnigent.inner.claude_sdk_executor import (
        ClaudeSDKExecutor,
        _ClaudeClientState,
    )

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor()

    live_client = fake_sdk.ClaudeSDKClient(options=None)
    fake_sdk.created_clients.clear()
    executor._clients["sess-1"] = _ClaudeClientState(client=live_client, model=None)

    messages = [
        {"role": "user", "content": "first question", "session_id": "sess-1"},
        {"role": "assistant", "content": "first answer", "session_id": "sess-1"},
        {"role": "user", "content": "second question", "session_id": "sess-1"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [e async for e in executor.run_turn(messages, [], "")]

    assert any(isinstance(e, TurnComplete) for e in events)
    assert not [e for e in events if isinstance(e, ExecutorError)]

    assert fake_sdk.created_clients == []
    assert executor._clients["sess-1"].client is live_client
    assert live_client.prompts == ["second question"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_window", "model_override"),
    [(4_200, None), (1_000_000, "small-window-model")],
)
async def test_fresh_client_replays_history_within_the_turn_models_window(
    declared_window, model_override
) -> None:
    """A restarted client's replay fits the declared window, or an override model's."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    fake_sdk = _make_recovery_fake_sdk([_SUMMARIZER_DOWN])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=declared_window)
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch(
            "omnigent.llms.context_window.get_model_context_window", return_value=4_200
        ) as catalog_lookup,
    ):
        events = [
            event
            async for event in executor.run_turn(
                messages, [], "", ExecutorConfig(model=model_override)
            )
        ]

    assert not [event for event in events if isinstance(event, ExecutorError)]
    [prompt] = fake_sdk.turn_clients[0].prompts
    assert fake_sdk.turn_clients[0].options.model == (model_override or "claude-sonnet-4-5")
    assert "[Earlier messages omitted to fit the model's context window: 2.]" in prompt
    assert "turn-1" not in prompt
    assert "turn-2" in prompt
    if model_override is None:
        catalog_lookup.assert_not_called()
    else:
        catalog_lookup.assert_called_once_with(model_override)


@pytest.mark.asyncio
async def test_unpinned_databricks_session_replays_within_its_default_models_window() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.databricks_executor import DatabricksCredentials

    with patch(
        "omnigent.inner.databricks_executor._read_databrickscfg",
        return_value=DatabricksCredentials(
            host="https://example.cloud.databricks.com", token="dapi_test_token"
        ),
    ):
        executor = ClaudeSDKExecutor(gateway=True)
    fake_sdk = _make_recovery_fake_sdk([_SUMMARIZER_DOWN])
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch(
            "omnigent.inner.claude_sdk_executor._resolve_databricks_claude_model",
            return_value="system.ai.claude-opus-5",
        ) as resolve_default,
        patch(
            "omnigent.llms.context_window.get_model_context_window", return_value=4_200
        ) as catalog_lookup,
    ):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert not [event for event in events if isinstance(event, ExecutorError)]
    [prompt] = fake_sdk.turn_clients[0].prompts
    assert "[Earlier messages omitted to fit the model's context window: 2.]" in prompt
    assert "turn-1" not in prompt
    assert "turn-2" in prompt
    catalog_lookup.assert_called_once_with("system.ai.claude-opus-5")
    resolve_default.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["200k", "-10"])
async def test_invalid_window_override_replays_within_the_default_window(
    monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.llms.context_window import DEFAULT_CONTEXT_WINDOW

    monkeypatch.setenv("AP_CONTEXT_WINDOW_OVERRIDE", override)
    fake_sdk = _make_recovery_fake_sdk([_SUMMARIZER_DOWN])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5")
    # Too large for half of the default window, but not for half of a 200k window.
    oldest = {"role": "user", "content": "oldest " + "x" * (2 * DEFAULT_CONTEXT_WINDOW)}
    messages = [
        oldest,
        {"role": "assistant", "content": "ok"},
        *_long_prior_messages(),
        {"role": "user", "content": "What next?"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert not [event for event in events if isinstance(event, ExecutorError)]
    [prompt] = fake_sdk.turn_clients[0].prompts
    assert "[Earlier messages omitted to fit the model's context window: 1.]" in prompt
    assert "oldest" not in prompt
    assert "turn-0" in prompt
    assert "What next?" in prompt


def test_replay_summary_options_keep_settings_but_no_hooks_or_managed_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summarizer reads the turn's settings without their hooks or any MCP tool."""
    from claude_agent_sdk.types import ClaudeAgentOptions, HookMatcher

    from omnigent.host import mcp_inventory
    from omnigent.inner.claude_sdk_executor import _replay_summary_options

    monkeypatch.setattr(
        mcp_inventory,
        "managed_claude_mcp_config",
        lambda: (True, {"corp search": {"command": "corp"}, "omnigent": {"command": "relay"}}),
    )
    turn = ClaudeAgentOptions(
        settings=json.dumps({"apiKeyHelper": "print-key", "hooks": {"SessionStart": []}}),
        disallowed_tools=["Bash"],
        plugins=[{"type": "local", "path": "/plugins/corp"}],
        setting_sources=["user", "project"],
    )
    sdk = SimpleNamespace(HookMatcher=HookMatcher)

    # A managed MCP config makes Claude Code refuse --strict-mcp-config, so its servers load.
    options = _replay_summary_options(sdk, turn, strict_mcp_config=False)

    assert json.loads(options.settings) == {
        "apiKeyHelper": "print-key",
        "hooks": {"SessionStart": []},
        "disableAllHooks": True,
    }
    assert options.setting_sources == ["user", "project"] and options.plugins == []
    # Each managed server is named too, for a CLI without the wildcard rule.
    assert options.disallowed_tools == ["Bash", "mcp__*", "mcp__corp_search", "mcp__omnigent"]
    assert json.loads(turn.settings) == {
        "apiKeyHelper": "print-key",
        "hooks": {"SessionStart": []},
    }
    assert turn.disallowed_tools == ["Bash"]
    # Settings that are not a JSON object cannot be extended, so no summarizer starts.
    with pytest.raises(ValueError):
        _replay_summary_options(sdk, replace(turn, settings="[]"), strict_mcp_config=True)


def _translated(executor, events):
    """Translate executor events the way the adapter streams them to the runner."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    emitted = []
    ctx = SimpleNamespace(emit=emitted.append, response_id="resp_replay")
    for event in events:
        adapter._translate_event(event, ctx)
    return emitted


@pytest.mark.asyncio
async def test_restored_history_over_budget_is_summarized_before_the_first_turn() -> None:
    """A rebuilt client summarizes what its replay cannot fit, and later rebuilds reuse it."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages
    from omnigent.server.schemas import CompactionCompletedEvent, CompactionInProgressEvent

    # One summarizer call per transcript chunk.
    summary_usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 7}
    fake_sdk = _make_recovery_fake_sdk(
        [
            {"result": text, "usage": summary_usage}
            for text in (
                "Code name BLUEHERON.",
                "BLUEHERON; turn-1 read.",
                "BLUEHERON; turns 1-2 read.",
            )
        ]
    )
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [
        {"role": "user", "content": "The project code name is BLUEHERON."},
        {"role": "assistant", "content": "Noted."},
        *_long_prior_messages(),
        {"role": "user", "content": "What is the project code name?", "session_id": "s1"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    emitted = _translated(executor, events)
    assert [type(event) for event in emitted] == [
        CompactionInProgressEvent,
        CompactionCompletedEvent,
    ]
    [turn_client] = fake_sdk.turn_clients
    requests = [client.prompts[0] for client in fake_sdk.summarizers]
    assert len(requests) == 3
    assert "BLUEHERON" in requests[0]
    assert "Code name BLUEHERON." in requests[1] and "turn-1" in requests[1]
    assert "turn-1 read." in requests[2] and "turn-2" in requests[2]
    turn_options = turn_client.options
    for client in fake_sdk.summarizers:
        assert client.disconnected
        options = client.options
        assert (options.tools, options.mcp_servers, options.max_turns) == ([], {}, 1)
        assert (options.skills, options.plugins, options.agents) == (None, [], None)
        # The same settings files as the turn, which defaulted them through its skills.
        assert turn_options.skills == "all" and turn_options.setting_sources is None
        assert options.setting_sources == ["user", "project"]
        # Hooks and plugins from those settings files stay off; the turn's own settings remain.
        assert json.loads(options.settings) == {
            **json.loads(turn_options.settings or "{}"),
            "disableAllHooks": True,
        }
        # Any tool a managed MCP config still exposes is refused in every mode, by a
        # deny rule that holds with hooks off and outranks a settings allow rule.
        assert options.disallowed_tools == ["mcp__*"]
        assert options.permission_mode == "default"
        assert list(options.hooks) == ["PreToolUse"]
        [deny_matcher] = options.hooks["PreToolUse"]
        denial = await deny_matcher.hooks[0]({"tool_name": "mcp__corp__write"}, "t1", {})
        assert denial["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert (await options.can_use_tool("mcp__corp__write", {}, None)).behavior == "deny"
    assert list(executor._clients) == ["s1"]
    # The turn bills its three summarizer calls on top of its own; window fill is its own call.
    usage = events[-1].usage
    assert (usage["input_tokens"], usage["output_tokens"]) == (10 + 300, 5 + 60)
    assert usage["cache_read_input_tokens"] == 21
    assert usage["total_tokens"] == 375 and usage["context_tokens"] == 15

    [completed] = [event for event in events if isinstance(event, CompactionComplete)]
    assert completed.summary == "BLUEHERON; turns 1-2 read."
    summary_item, *retained = completed.compacted_messages
    assert summary_item["role"] == "user"
    assert summary_item["content"].endswith("\n\nBLUEHERON; turns 1-2 read.")
    assert retained == [
        {"type": "message", "role": "assistant", "content": _long_prior_messages()[3]["content"]},
        {"type": "message", "role": "user", "content": "What is the project code name?"},
    ]
    [prompt] = turn_client.prompts
    assert "BLUEHERON; turns 1-2 read." in prompt and "turn-3" in prompt
    assert "turn-2" not in prompt and "omitted" not in prompt

    # A later rebuild replays the persisted checkpoint as-is.
    rebuilt_sdk = _make_recovery_fake_sdk()
    rebuilt = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    history = _translate_input_to_messages(
        [
            *completed.compacted_messages,
            {"type": "message", "role": "assistant", "content": "BLUEHERON"},
            {"type": "message", "role": "user", "content": "Thanks"},
        ],
        include_tool_history=True,
    )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=rebuilt_sdk):
        rebuilt_events = [event async for event in rebuilt.run_turn(history, [], "")]
    assert _translated(rebuilt, rebuilt_events) == []
    assert rebuilt_sdk.summarizers == []
    [[rebuilt_prompt]] = [client.prompts for client in rebuilt_sdk.turn_clients]
    assert "BLUEHERON; turns 1-2 read." in rebuilt_prompt and "turn-3" in rebuilt_prompt

    # Once later history outgrows the replay again, the checkpoint is summarized with it.
    grown_sdk = _make_recovery_fake_sdk()
    grown = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    grown_history = _translate_input_to_messages(
        [
            *completed.compacted_messages,
            *({"type": "message", **message} for message in _long_prior_messages()),
            {"type": "message", "role": "user", "content": "Code name, again?"},
        ],
        include_tool_history=True,
    )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=grown_sdk):
        grown_events = [event async for event in grown.run_turn(grown_history, [], "")]
    [regrown] = [event for event in grown_events if isinstance(event, CompactionComplete)]
    assert "BLUEHERON; turns 1-2 read." in grown_sdk.summarizers[0].prompts[0]
    [[grown_prompt]] = [client.prompts for client in grown_sdk.turn_clients]
    assert regrown.summary in grown_prompt and "omitted" not in grown_prompt
    assert "BLUEHERON; turns 1-2 read." not in grown_prompt


class _StoredSessionServer:
    """A session's items in a real conversation store, read and written as the server does."""

    def __init__(self, db_uri: str) -> None:
        from omnigent.stores.conversation_store.sqlalchemy_store import (
            SqlAlchemyConversationStore,
        )

        self.store = SqlAlchemyConversationStore(db_uri)
        self.session_id = self.store.create_conversation().id
        self.before_write: Callable[[], None] | None = None
        self.posts: list[dict] = []

    def add(self, role: str, text: str) -> str:
        from omnigent.entities import MessageData, NewConversationItem

        kind = "input_text" if role == "user" else "output_text"
        message = MessageData(
            role=role,
            content=[{"type": kind, "text": text}],
            agent=None if role == "user" else "worker",
        )
        [item] = self.store.append(
            self.session_id,
            [NewConversationItem(type="message", response_id=f"resp_{text[:8]}", data=message)],
        )
        return item.id

    @property
    def items(self) -> list[dict]:
        return [item.to_api_dict() for item in self.store.list_items(self.session_id).data]

    async def get(self, url: str, **kwargs):
        import httpx

        assert url.endswith("/items")
        params = kwargs.get("params") or {}
        items = self.items[::-1] if params.get("order") == "desc" else self.items
        if "limit" in params:
            items = items[: int(params["limit"])]
        return httpx.Response(
            200,
            json={"data": items, "has_more": False},
            request=httpx.Request("GET", url),
        )

    async def post(self, url: str, **kwargs):
        import httpx

        from omnigent.entities import NewConversationItem
        from omnigent.entities.conversation import parse_item_data

        body = kwargs["json"]
        assert body["type"] == "compaction"
        self.posts.append(body)
        if self.before_write is not None:
            self.before_write()
        item = NewConversationItem(
            type="compaction",
            response_id="compact_1",
            data=parse_item_data("compaction", body["data"]),
        )
        stored = self.store.append(
            self.session_id, [item], after_item_id=body.get("after_item_id")
        )
        return httpx.Response(202 if stored else 409, json={}, request=httpx.Request("POST", url))


def _item_text(item: dict) -> str:
    content = item["content"]
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["no-follow-up", "follow-up-mid-summary", "follow-up-at-write", "older-server"]
)
async def test_message_sent_while_restored_history_is_summarized_survives_reload(
    scenario: str, db_uri: str
) -> None:
    """A follow-up stored before the checkpoint is written replays once on a cold reload."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionStarted
    from omnigent.runner.session_history import build_session_history
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages
    from omnigent.server.schemas import CompactionCompletedEvent

    follow_up = "Also, who owns it?"
    server = _StoredSessionServer(db_uri)
    for message in _long_prior_messages():
        server.add(message["role"], message["content"])
    ask_id = server.add("user", "What is the project code name?")
    if scenario == "follow-up-at-write":
        server.before_write = lambda: server.add("user", follow_up)
    session_id = server.session_id
    history = build_session_history(
        _background_tasks=set(),
        _last_server_item_id={},
        _persist_cancellation_items=AsyncMock(),
        _session_histories={},
        _session_spec_cache={},
        server_client=server,  # type: ignore[arg-type]
        server_stores_checkpoints=lambda: scenario != "older-server",
    )
    summary_paused = asyncio.Event()
    fake_sdk = _make_recovery_fake_sdk([summary_paused])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = _translate_input_to_messages(
        await history.load_history_as_input(session_id), include_tool_history=True
    )
    events = []
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        async for event in executor.run_turn(messages, [], ""):
            events.append(event)
            if isinstance(event, CompactionStarted):
                if scenario == "follow-up-mid-summary":
                    # The server stores a follow-up while the runner holds it for the next turn.
                    server.add("user", follow_up)
                summary_paused.set()
    assert isinstance(events[-1], TurnComplete)
    [completed] = [
        event
        for event in _translated(executor, events)
        if isinstance(event, CompactionCompletedEvent)
    ]
    assert completed.covered_item_id == ask_id
    assert await history.handle_harness_compaction(session_id, completed.model_dump())
    server.add("assistant", "It is BLUEHERON.")

    # Every runner version replays a compaction row's messages, then only later items,
    # so a row stored after the follow-up would hide it.
    rows = [item for item in server.items if item["type"] == "compaction"]
    sent_follow_up = scenario.startswith("follow-up")
    if scenario == "older-server":
        assert server.posts == [] and rows == []
    elif sent_follow_up:
        assert [post["after_item_id"] for post in server.posts] == [ask_id]
        assert rows == []
    else:
        [row] = rows
        assert row["last_item_id"] == ask_id and row.get("covered_item_id") is None
        assert server.items[-2]["id"] == row["id"]

    reloaded = await history.load_history_as_input(session_id)
    texts = [_item_text(item) for item in reloaded]
    expected_tail = ["What is the project code name?", "It is BLUEHERON."]
    if sent_follow_up:
        expected_tail.insert(1, follow_up)
    assert texts[-len(expected_tail) :] == expected_tail
    assert texts.count(follow_up) == int(sent_follow_up)
    if scenario == "no-follow-up":
        assert texts[:-1] == [_item_text(item) for item in completed.compacted_messages]
        return
    if not sent_follow_up:
        return

    # A cold claude-sdk client sends the follow-up from the reloaded history exactly once.
    cold_sdk = _make_recovery_fake_sdk()
    cold = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    cold_history = _translate_input_to_messages(
        [*reloaded, {"type": "message", "role": "user", "content": "Thanks"}],
        include_tool_history=True,
    )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=cold_sdk):
        [event async for event in cold.run_turn(cold_history, [], "")]
    [[cold_prompt]] = [client.prompts for client in cold_sdk.turn_clients]
    assert (await _sent_text(cold_prompt)).count(follow_up) == 1


async def _sent_text(prompt) -> str:
    """A recorded CLI prompt as text: a string, or its structured frames as JSON."""
    if isinstance(prompt, str):
        return prompt
    return json.dumps([frame async for frame in prompt])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "pdf", "text_file"])
@pytest.mark.parametrize("position", ["latest", "retained", "summarized"])
async def test_restored_history_attachments_survive_the_stored_checkpoint(kind, position) -> None:
    """Summarized attachments reach the summarizer; retained ones are stored by reference."""
    import httpx

    from omnigent.entities.conversation import CompactionData
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete
    from omnigent.inner.native_attachments import resolve_session_item_file_references
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    payload = b"The vault code is HERON-7. " * 8
    encoded = base64.b64encode(payload).decode()
    content_type, block_type = {
        "image": ("image/png", "input_image"),
        "pdf": ("application/pdf", "input_file"),
        "text_file": ("text/plain", "input_file"),
    }[kind]
    # An image or PDF reaches the model as its bytes; a text file as its decoded text.
    model_sees = "HERON-7" if kind == "text_file" else encoded

    def serve_upload(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json={"content_type": content_type, "name": "upload"})

    def message(role, text, attached=False):
        blocks = [{"type": "input_text", "text": text}]
        if attached:
            blocks.insert(0, {"type": block_type, "file_id": "file_upload"})
        return {"type": "message", "role": role, "content": blocks}

    async def resolve(items):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(serve_upload), base_url="https://example.test"
        ) as server:
            return await resolve_session_item_file_references(
                server, session_id="s1", items=[dict(item) for item in items]
            )

    # Stored items keep the upload's file_id; the runner inlines its bytes.
    stored = [
        message("user", "Here is the upload.", attached=position == "summarized"),
        message("assistant", "Noted."),
        *({"type": "message", **prior} for prior in _long_prior_messages() * 2),
        message("user", "Look at this.", attached=position == "retained"),
        message("assistant", "Seen."),
        message("user", "What is the vault code?", attached=position == "latest"),
    ]
    messages = [
        {"role": item["role"], "content": item["content"]} for item in await resolve(stored)
    ]
    fake_sdk = _make_recovery_fake_sdk()
    # Room to retain an image, which the replay counts as 2,000 tokens.
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=8_400)
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    [completed] = [event for event in events if isinstance(event, CompactionComplete)]
    summarized = await _sent_text(fake_sdk.summarizers[0].prompts[0])
    assert ("HERON-7" in summarized or encoded in summarized) is (position == "summarized")
    if position == "summarized" and kind != "text_file":
        # The summarizer sees the attachment itself, not a placeholder.
        assert f'"type": "{"image" if kind == "image" else "document"}"' in summarized
    [[prompt]] = [client.prompts for client in fake_sdk.turn_clients]
    sent = await _sent_text(prompt)
    assert "turn-0" not in sent and completed.summary in sent
    assert (model_sees in sent) is (position != "summarized")

    # Storage keeps the checkpoint whole: a retained upload is held by reference only.
    persisted = CompactionData(
        summary=completed.summary,
        last_item_id="item_1",
        token_count=completed.token_count,
        compacted_messages=completed.compacted_messages,
    )
    assert persisted.compacted_messages == completed.compacted_messages
    checkpoint = json.dumps(completed.compacted_messages)
    assert encoded not in checkpoint and "HERON-7" not in checkpoint
    assert ('"file_id": "file_upload"' in checkpoint) is (position != "summarized")

    # A reload resolves the reference again, so the next rebuild sends the upload.
    reloaded = await resolve([{"type": "compaction", **persisted.model_dump()}])
    rebuilt_sdk = _make_recovery_fake_sdk()
    # Wide enough that the now-older upload is replayed rather than summarized.
    rebuilt = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=20_000)
    history = _translate_input_to_messages(
        [
            *reloaded[0]["compacted_messages"],
            {"type": "message", "role": "assistant", "content": "Done."},
            {"type": "message", "role": "user", "content": "Thanks"},
        ],
        include_tool_history=True,
    )
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=rebuilt_sdk):
        rebuilt_events = [event async for event in rebuilt.run_turn(history, [], "")]
    assert isinstance(rebuilt_events[-1], TurnComplete) and rebuilt_sdk.summarizers == []
    [[rebuilt_prompt]] = [client.prompts for client in rebuilt_sdk.turn_clients]
    rebuilt_sent = await _sent_text(rebuilt_prompt)
    assert completed.summary in rebuilt_sent
    assert (model_sees in rebuilt_sent) is (position != "summarized")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "summarizer_reply",
    [
        _SUMMARIZER_DOWN,
        "",
        {"result": "cut off", "stop_reason": "max_tokens"},
        {"result": "overloaded", "is_error": True, "subtype": "error_during_execution"},
        "deadline",
        "partial-then-eof",
        "partial-then-error",
        "truncated-assistant",
        "assistant-error",
    ],
)
async def test_restored_history_summarizer_failure_falls_back_to_trimming(
    summarizer_reply, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_agent_sdk.types import AssistantMessage as SDKAssistantMessage
    from claude_agent_sdk.types import TextBlock as SDKTextBlock

    from omnigent.inner import claude_sdk_executor
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete
    from omnigent.server.schemas import CompactionFailedEvent, CompactionInProgressEvent

    deadline = summarizer_reply == "deadline"
    if deadline:
        # The summarizer never answers; the total deadline ends the wait.
        monkeypatch.setattr(claude_sdk_executor, "_REPLAY_COMPACTION_TIMEOUT_SECONDS", 1.0)
        summarizer_reply = asyncio.Event()
    # Calls that end before a successful result; the CLI repeats usage on each block.
    partial_call = {
        "partial-then-eof": ({}, []),
        "partial-then-error": ({}, [_SUMMARIZER_DOWN]),
        "truncated-assistant": ({"stop_reason": "max_tokens"}, ["cut off"]),
        "assistant-error": ({"error": "rate_limit"}, ["rate limited"]),
    }.get(summarizer_reply if isinstance(summarizer_reply, str) else "")
    if partial_call is not None:
        fields, tail = partial_call
        summarizer_reply = [
            *(
                SDKAssistantMessage(
                    content=[SDKTextBlock(text=text)],
                    model="claude-sonnet-4-5",
                    usage={"input_tokens": 7, "output_tokens": 3},
                    message_id="msg_partial",
                    **fields,
                )
                for text in ("partial ", "summary")
            ),
            *tail,
        ]
    fake_sdk = _make_recovery_fake_sdk([summarizer_reply])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    assert not any(isinstance(event, CompactionComplete) for event in events)
    assert [type(event) for event in _translated(executor, events)] == [
        CompactionInProgressEvent,
        CompactionFailedEvent,
    ]
    [summarizer] = fake_sdk.summarizers
    assert "turn-0" in summarizer.prompts[0]
    # Only the turn's own client remains; the summarizer's is closed and unregistered.
    assert set(executor._clients) == {"default"} and executor._replay_compactions == {}
    [turn_client] = fake_sdk.turn_clients
    [prompt] = turn_client.prompts
    assert "[Earlier messages omitted to fit the model's context window: 2.]" in prompt
    assert "turn-1" not in prompt and "turn-2" in prompt
    # A summarizer call that returned before failing is still billed; window fill is not.
    billed = 10 + (10 if isinstance(summarizer_reply, (str, dict)) else 0)
    if partial_call is not None:
        billed = 10 + 7
    assert events[-1].usage["input_tokens"] == billed
    assert events[-1].usage["context_tokens"] == 15
    await executor.close()
    if deadline:
        # A summarizer cut off by the deadline has its CLI stopped in the background.
        async with asyncio.timeout(5):
            while not summarizer.process.terminate.called:
                await asyncio.sleep(0.01)
    else:
        assert summarizer.disconnected


@pytest.mark.asyncio
async def test_restored_history_too_large_to_summarize_is_trimmed_without_calls() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionFailed

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [*(_long_prior_messages() * 3), {"role": "user", "content": "What next?"}]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    assert any(isinstance(event, CompactionFailed) for event in events)
    assert fake_sdk.summarizers == []
    [turn_client] = fake_sdk.turn_clients
    assert "[Earlier messages omitted" in turn_client.prompts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rejected", "action"),
    [
        ("turn", "POLICY_ACTION_DENY"),
        ("summary_request", "POLICY_ACTION_DENY"),
        ("summary_request", "POLICY_ACTION_ASK"),
        ("summary_response", "POLICY_ACTION_DENY"),
        ("rebuilt_turn", "POLICY_ACTION_DENY"),
    ],
)
async def test_policy_denied_turn_summarizes_nothing(rejected, action) -> None:
    """Policies govern each summarizer round trip; rejected content never ships or persists."""
    from omnigent.inner.claude_sdk_executor import _REPLAY_SUMMARY_HEADING, ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete, CompactionFailed

    fake_sdk = _make_recovery_fake_sdk(["SECRET SUMMARY"])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    seen = []

    async def evaluate(phase, data):
        summary_call = data.get("replay_summary") is True
        seen.append((phase, summary_call, data))
        turn_request = phase == "PHASE_LLM_REQUEST" and not summary_call
        blocked = {
            "turn": turn_request,
            "summary_request": phase == "PHASE_LLM_REQUEST" and summary_call,
            "summary_response": phase == "PHASE_LLM_RESPONSE" and summary_call,
            # The turn's prompt once it carries the summary.
            "rebuilt_turn": turn_request and _REPLAY_SUMMARY_HEADING in data["last_user_message"],
        }[rejected]
        return SimpleNamespace(action=action if blocked else "POLICY_ACTION_ALLOW", reason="no")

    executor._policy_evaluator = evaluate
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert not any(isinstance(event, CompactionComplete) for event in events)
    if rejected == "turn":
        assert [type(event) for event in events] == [ExecutorError]
        assert fake_sdk.summarizers == []
        assert [client.prompts for client in fake_sdk.turn_clients] == [[]]
        return
    assert any(isinstance(event, CompactionFailed) for event in events)
    assert isinstance(events[-1], TurnComplete)
    phases = [(phase, summary_call) for phase, summary_call, _ in seen]
    # The summary request itself is checked, carrying the omitted history.
    summary_requests = [
        data for phase, call, data in seen if call and phase == "PHASE_LLM_REQUEST"
    ]
    assert "turn-0" in summary_requests[0]["last_user_message"]
    if rejected == "summary_request":
        # The request was refused before any summarizer CLI received it.
        assert fake_sdk.summarizers == []
        assert ("PHASE_LLM_RESPONSE", True) not in phases
    else:
        assert fake_sdk.summarizers[0].prompts and ("PHASE_LLM_RESPONSE", True) in phases
    # The turn falls back to the replay its own request check allowed.
    [prompt] = fake_sdk.turn_clients[0].prompts
    assert "SECRET SUMMARY" not in prompt and _REPLAY_SUMMARY_HEADING not in prompt
    assert "[Earlier messages omitted to fit the model's context window: 2.]" in prompt


@pytest.mark.asyncio
async def test_restored_history_that_fits_is_replayed_without_summarizing() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=200_000)
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    assert _translated(executor, events) == []
    assert fake_sdk.summarizers == []
    [[prompt]] = [client.prompts for client in fake_sdk.turn_clients]
    assert "turn-0" in prompt and "omitted" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("rounds", ["refit", "exhausted"])
async def test_summary_that_still_overflows_the_replay_is_summarized_again(rounds) -> None:
    from omnigent.inner.claude_sdk_executor import _REPLAY_SUMMARY_HEADING, ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete, CompactionFailed

    # One reply per omitted message; the third summary alone exceeds the replay budget.
    verbose = "verbose " * 500
    later = ["short"] if rounds == "refit" else [verbose, verbose]
    fake_sdk = _make_recovery_fake_sdk(["a", "b", verbose, *later])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    second_round = fake_sdk.summarizers[3].prompts[0]
    assert _REPLAY_SUMMARY_HEADING in second_round and "verbose" in second_round
    [prompt] = fake_sdk.turn_clients[0].prompts
    if rounds == "refit":
        [completed] = [event for event in events if isinstance(event, CompactionComplete)]
        assert completed.summary == "short"
        assert len(fake_sdk.summarizers) == 4
        assert "short" in prompt and "verbose" not in prompt and "omitted" not in prompt
    else:
        # Three rounds that never fit end in the old trimming, with nothing persisted.
        assert len(fake_sdk.summarizers) == 5
        assert any(isinstance(event, CompactionFailed) for event in events)
        assert not any(isinstance(event, CompactionComplete) for event in events)
        assert "[Earlier messages omitted" in prompt and "verbose" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_model", ["claude-sonnet-4-5", None])
async def test_cold_compact_command_summarizes_the_whole_restored_history(pinned_model) -> None:
    from omnigent.inner.claude_sdk_executor import _REPLAY_SUMMARY_HEADING, ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete

    fake_sdk = _make_recovery_fake_sdk(
        [
            {
                "result": "Everything so far.",
                "usage": {"input_tokens": 400, "output_tokens": 30},
                "model": "claude-opus-4-8",
            }
        ]
    )
    executor = ClaudeSDKExecutor(model=pinned_model)
    evaluated = []

    async def deny_summary_bearing_turns(phase, data):
        evaluated.append((phase, data))
        # A cold /compact never sends the rebuilt turn, so this check must not veto it.
        summary_turn = not data.get("replay_summary") and _REPLAY_SUMMARY_HEADING in data.get(
            "last_user_message", ""
        )
        return SimpleNamespace(
            action="POLICY_ACTION_DENY" if summary_turn else "POLICY_ACTION_ALLOW", reason="no"
        )

    executor._policy_evaluator = deny_summary_bearing_turns
    fact = base64.b64encode(b"Deploy key is OSPREY-42.").decode()
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Notes attached."},
                {"type": "input_file", "file_data": f"data:text/plain;base64,{fact}"},
            ],
        },
        *_long_prior_messages(),
        {"role": "user", "content": [{"type": "input_text", "text": "/compact"}]},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    [completed] = [event for event in events if isinstance(event, CompactionComplete)]
    [summary_item] = completed.compacted_messages
    assert summary_item["content"].endswith("Everything so far.")
    assert isinstance(events[-1], TurnComplete) and events[-1].response is None
    [summarizer] = fake_sdk.summarizers
    request = summarizer.prompts[0]
    assert "Deploy key is OSPREY-42." in request
    assert "turn-0" in request and "/compact" not in request
    # The turn's client never received the history, so it is not kept for later turns.
    [turn_client] = fake_sdk.turn_clients
    assert turn_client.prompts == [] and turn_client.disconnected
    assert executor._clients == {}
    # The summarizer is the only model call, so the turn bills it, on the model the CLI
    # reported, and measures no window.
    assert events[-1].usage == {
        "input_tokens": 400,
        "output_tokens": 30,
        "total_tokens": 430,
        "model": "claude-opus-4-8",
    }
    assert completed.model == "claude-opus-4-8"
    [summary_response] = [data for phase, data in evaluated if phase == "PHASE_LLM_RESPONSE"]
    assert summary_response["model"] == "claude-opus-4-8"


@pytest.mark.asyncio
async def test_oversized_message_is_summarized_across_chunks() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete

    fake_sdk = _make_recovery_fake_sdk(["head", "tail"])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    # Larger than one summarizer request (1,680 estimated tokens), fact at the very end.
    oversized = "x" * 6_000 + " The release ships on MARCH-9."
    messages = [
        {"role": "user", "content": oversized},
        *_long_prior_messages()[1:],
        {"role": "user", "content": "What next?"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert any(isinstance(event, CompactionComplete) for event in events)
    requests = [client.prompts[0] for client in fake_sdk.summarizers]
    # The message's suffix reaches the next request, after the first part's summary.
    assert "MARCH-9" not in requests[0]
    assert "MARCH-9" in requests[1] and "head" in requests[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["interrupt", "cancel", "close", "aclose"])
async def test_interrupt_stops_a_restored_history_summary(stop) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionFailed, CompactionStarted, TurnCancelled

    fake_sdk = _make_recovery_fake_sdk([asyncio.Event()])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [
        *_long_prior_messages(),
        {"role": "user", "content": "What next?", "session_id": "s1"},
    ]

    async def run_turn():
        return [event async for event in executor.run_turn(messages, [], "")]

    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        if stop == "aclose":
            # The consumer abandons the turn while it waits on the summary.
            stream = executor.run_turn(messages, [], "")
            assert isinstance(await anext(stream), CompactionStarted)
            await stream.aclose()
        else:
            turn = asyncio.create_task(run_turn())
            async with asyncio.timeout(5):
                while not (fake_sdk.summarizers and fake_sdk.summarizers[0].prompts):
                    await asyncio.sleep(0.01)
            if stop == "cancel":
                turn.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await turn
            else:
                if stop == "interrupt":
                    assert await executor.interrupt_session("s1")
                else:
                    await executor.close()
                events = await asyncio.wait_for(turn, timeout=5)
                assert [type(event) for event in events[-2:]] == [CompactionFailed, TurnCancelled]

    # The unprimed turn client is gone, so a later turn replays the history again.
    assert "s1" not in executor._clients and executor._replay_compactions == {}
    assert len(fake_sdk.summarizers) <= 1 and len(fake_sdk.turn_clients) == 1
    assert fake_sdk.turn_clients[0].prompts == []
    await executor.close()


@pytest.mark.asyncio
async def test_watchdog_failure_bills_the_summary_chunks_already_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary the harness watchdog fails still bills its requests, the active one too."""
    from claude_agent_sdk.types import AssistantMessage as SDKAssistantMessage

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.runtime.harnesses import _scaffold
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", 0.5)
    # The second summary request reports its usage, then never finishes.
    active_call = SDKAssistantMessage(
        content=[], model="claude-sonnet-4-5", usage={"input_tokens": 7, "output_tokens": 3}
    )
    fake_sdk = _make_recovery_fake_sdk(
        [
            {"result": "a", "usage": {"input_tokens": 120, "output_tokens": 9}},
            [active_call, asyncio.Event()],
        ]
    )
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)

    async def allow(phase, data):
        return SimpleNamespace(action="POLICY_ACTION_ALLOW", reason=None)

    executor._policy_evaluator = allow
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    ctx = TurnContext("resp_watchdog", asyncio.Queue(), asyncio.Event())
    request = CreateResponseRequest(
        model="test-agent",
        input=[
            {"type": "message", **message}
            for message in [*_long_prior_messages(), {"role": "user", "content": "What next?"}]
        ],
    )
    try:
        with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
            run_task = asyncio.create_task(adapter._guarded_run_turn(request, ctx))
            with pytest.raises(RuntimeError, match="idle watchdog"):
                await asyncio.wait_for(asyncio.shield(run_task), timeout=10)
        terminal = await adapter._build_terminal_event(
            ctx, model="test-agent", run_task=run_task, sequence=1
        )
    finally:
        await adapter.on_shutdown()

    assert len(fake_sdk.summarizers) == 2 and fake_sdk.turn_clients[0].prompts == []
    assert terminal.type == "response.failed"
    usage = terminal.response.usage
    assert (usage.input_tokens, usage.output_tokens) == (127, 12)
    assert usage.model == "claude-sonnet-4-5"


@pytest.mark.asyncio
async def test_close_while_a_rebuilt_turn_starts_launches_no_summarizer() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import TurnCancelled

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    policy_reached = asyncio.Event()
    release_policy = asyncio.Event()

    async def slow_allow(phase, data):
        policy_reached.set()
        await release_policy.wait()
        return SimpleNamespace(action="POLICY_ACTION_ALLOW", reason=None)

    executor._policy_evaluator = slow_allow
    messages = [*_long_prior_messages(), {"role": "user", "content": "What next?"}]

    async def run_turn():
        return [event async for event in executor.run_turn(messages, [], "")]

    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        turn = asyncio.create_task(run_turn())
        await asyncio.wait_for(policy_reached.wait(), timeout=5)
        await executor.close()
        release_policy.set()
        events = await asyncio.wait_for(turn, timeout=5)

    assert isinstance(events[-1], TurnCancelled)
    assert fake_sdk.summarizers == []
    assert fake_sdk.turn_clients[0].prompts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rounds", ["refit", "exhausted"])
async def test_cold_compact_summary_must_fit_the_replay(rounds) -> None:
    from omnigent.inner.claude_sdk_executor import _REPLAY_SUMMARY_HEADING, ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete, CompactionFailed

    # Four summarizer calls cover the history; the last summary alone exceeds the budget.
    verbose = "verbose " * 1_000
    later = ["a", "short"] if rounds == "refit" else [verbose] * 4
    fake_sdk = _make_recovery_fake_sdk(["a", "b", "c", verbose, *later])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [
        *_long_prior_messages(),
        {"role": "user", "content": [{"type": "input_text", "text": "/compact"}]},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    second_round = fake_sdk.summarizers[4].prompts[0]
    assert _REPLAY_SUMMARY_HEADING in second_round and "verbose" in second_round
    assert isinstance(events[-1], TurnComplete) and events[-1].response is None
    if rounds == "refit":
        [completed] = [event for event in events if isinstance(event, CompactionComplete)]
        assert completed.summary == "short"
    else:
        # Nothing that would overflow the next replay is saved.
        assert len(fake_sdk.summarizers) == 8
        assert any(isinstance(event, CompactionFailed) for event in events)
        assert not any(isinstance(event, CompactionComplete) for event in events)


@pytest.mark.asyncio
async def test_failed_turn_bills_its_summarizer_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor()

    async def failing_turn(messages, tools, system_prompt, config, billing):
        billing.add({"input_tokens": 70, "cache_creation_input_tokens": 3}, "m")
        yield ExecutorError(message="boom", usage={"input_tokens": 5, "context_tokens": 9})

    monkeypatch.setattr(executor, "_run_turn_events", failing_turn)
    [error] = [event async for event in executor.run_turn([], [], "")]
    assert error.usage == {
        "input_tokens": 75,
        "cache_creation_input_tokens": 3,
        "context_tokens": 9,
        "total_tokens": 75,
        "model": "m",
    }


def test_replay_summary_chunks_count_their_separators() -> None:
    from omnigent.inner.claude_sdk_executor import _replay_summary_chunks

    # Each message renders as "user: a" (7 bytes); two joined take 16 bytes.
    messages = [{"role": "user", "content": "a"}] * 3
    chunks = _replay_summary_chunks(messages, 5)  # 15 bytes per transcript
    assert chunks == [[{"type": "text", "text": "user: a"}]] * 3
    assert _replay_summary_chunks(messages, 6) == [
        [{"type": "text", "text": "user: a\n\nuser: a"}],
        [{"type": "text", "text": "user: a"}],
    ]


def test_replay_summary_chunks_send_images_as_blocks() -> None:
    from omnigent.inner.claude_sdk_executor import _replay_summary_chunks

    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    pictured = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "see"},
                image,
                {"type": "input_text", "text": "ok"},
            ],
        }
    ]
    # The image is counted as 2,000 tokens and kept whole between its text.
    [chunk] = _replay_summary_chunks(pictured, 2_010)
    assert chunk == [
        {"type": "text", "text": "user: see"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
        {"type": "text", "text": "ok"},
    ]
    # One that no transcript can hold is not summarized at all.
    with pytest.raises(RuntimeError):
        _replay_summary_chunks(pictured, 1_000)


def test_replay_summary_text_splits_on_character_boundaries() -> None:
    from omnigent.inner.claude_sdk_executor import _split_utf8

    text = "é€😀a" * 7
    for max_bytes in range(4, 12):
        pieces = _split_utf8(text, max_bytes)
        assert "".join(pieces) == text
        assert all(0 < len(piece.encode()) <= max_bytes for piece in pieces)
    # A lone surrogate from JSON input cannot be encoded; it is replaced, not raised.
    assert _split_utf8("\ud83d", 4) == ["?"]


@pytest.mark.asyncio
async def test_interrupt_after_the_summary_cancels_before_the_turn_starts() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete, TurnCancelled

    fake_sdk = _make_recovery_fake_sdk(["a", "b", "c"])
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    messages = [
        *_long_prior_messages(),
        {"role": "user", "content": "What next?", "session_id": "s1"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = []
        async for event in executor.run_turn(messages, [], ""):
            events.append(event)
            if isinstance(event, CompactionComplete):
                assert await executor.interrupt_session("s1")

    assert isinstance(events[-1], TurnCancelled)
    # The cancelled turn still bills the three summarizer calls it made.
    assert events[-1].usage["input_tokens"] == 30 and "context_tokens" not in events[-1].usage
    assert len(fake_sdk.summarizers) == 3
    [turn_client] = fake_sdk.turn_clients
    assert turn_client.prompts == [] and turn_client.disconnected
    assert executor._clients == {}


def test_checkpoint_keeps_tool_history_as_assistant_text() -> None:
    from omnigent.inner.claude_sdk_executor import _checkpoint_item

    call = {"role": "tool_call", "content": {"tool": "Read", "args": {"path": "a.py"}}}
    result = {"role": "tool_result", "content": "print('hi')"}
    assert _checkpoint_item(call) == {
        "type": "message",
        "role": "assistant",
        "content": 'tool call: {"tool": "Read", "args": {"path": "a.py"}}',
    }
    assert _checkpoint_item(result) == {
        "type": "message",
        "role": "assistant",
        "content": "tool result: print('hi')",
    }


_QUOTED_DATA_URI = "url(data:font/woff2;base64," + "A" * 400 + ")"
_INLINE_IMAGE = {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 400}
_RESIZE_NOTICE = framework_notice_block({"width": 9, "height": 9})
_SENDER_NOTICE = framework_text_notice_block('Message sender: "alice@example.com"')


@pytest.mark.parametrize(
    ("message", "survives"),
    [
        ({"role": "assistant", "content": f"The CSS has {_QUOTED_DATA_URI}."}, True),
        ({"role": "tool_result", "content": _QUOTED_DATA_URI}, True),
        ({"role": "user", "content": [{"type": "input_text", "text": _QUOTED_DATA_URI}]}, True),
        ({"role": "user", "content": [{"type": "input_image", "file_id": "file_1"}]}, True),
        ({"role": "user", "content": [_INLINE_IMAGE]}, False),
        (
            {
                "role": "user",
                "content": [
                    {"type": "input_file", "file_data": "data:text/plain;base64," + "A" * 400}
                ],
            },
            False,
        ),
        (
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}, _RESIZE_NOTICE],
            },
            True,
        ),
        (
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}, _SENDER_NOTICE],
            },
            True,
        ),
    ],
)
def test_checkpoint_survives_storage_only_with_its_attachments(message, survives) -> None:
    """Storage may shorten quoted text, but not drop an attachment a reload cannot fetch."""
    from omnigent.inner.claude_sdk_executor import _checkpoint_survives_storage

    assert _checkpoint_survives_storage([message]) is survives


@pytest.mark.asyncio
async def test_sender_notice_on_the_latest_message_is_left_out_of_the_checkpoint() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import CompactionComplete
    from omnigent.server.message_sender import runner_message_content

    fake_sdk = _make_recovery_fake_sdk([{"result": "Code name BLUEHERON."}] * 5)
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5", context_window=4_200)
    question = [{"type": "input_text", "text": "What is the project code name?"}]
    delivered = runner_message_content(question, "alice@example.com", "claude-sdk")
    messages = [
        {"role": "user", "content": "The project code name is BLUEHERON."},
        *_long_prior_messages(),
        {"role": "user", "content": delivered, "session_id": "s1"},
    ]
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        events = [event async for event in executor.run_turn(messages, [], "")]

    assert isinstance(events[-1], TurnComplete)
    assert fake_sdk.summarizers
    [completed] = [event for event in events if isinstance(event, CompactionComplete)]
    assert completed.compacted_messages[-1] == {
        "type": "message",
        "role": "user",
        "content": question,
    }
    assert messages[-1]["content"] == delivered


@pytest.mark.asyncio
async def test_first_turn_skips_the_context_window_lookup() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor(model="claude-sonnet-4-5")
    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch("omnigent.inner.claude_sdk_executor._resolve_replay_context_window") as resolve,
    ):
        events = [
            event async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "")
        ]

    assert any(isinstance(event, TurnComplete) for event in events)
    assert fake_sdk.created_clients[0].prompts == ["hi"]
    resolve.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_effort", [None, "low"])
@pytest.mark.parametrize(
    "compact_content",
    [
        None,
        "/compact",
        [{"type": "text", "text": "/compact"}],
        [{"type": "input_text", "text": "/compact"}],
    ],
)
async def test_effort_changes_rebuild_client_with_history(initial_effort, compact_content) -> None:
    """Changing or clearing effort reaches the next query without losing history."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.inner.executor import ExecutorConfig

    fake_sdk = _make_recovery_fake_sdk()
    executor = ClaudeSDKExecutor()
    messages = []
    efforts = [initial_effort, "max", "max", None]
    with (
        patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk),
        patch.object(executor, "_force_close_client", new_callable=AsyncMock) as close,
    ):
        for index, effort in enumerate(efforts):
            if index == 1:
                initial_client = executor._clients["effort"].client
                if compact_content is not None:
                    messages.append({"role": "user", "content": compact_content})
                    compact_events = [
                        event
                        async for event in executor.run_turn(
                            messages, [], "", ExecutorConfig(extra={"reasoning_effort": effort})
                        )
                    ]
                    assert not [
                        event for event in compact_events if isinstance(event, ExecutorError)
                    ]
                    assert executor._clients["effort"].client is initial_client
                    assert executor._clients["effort"].effort == initial_effort
                    assert initial_client.prompts[-1] == "/compact"
                    messages.append({"role": "assistant", "content": "compacted summary"})
                # No pending input must not replay an already-completed turn.
                query_count = len(initial_client.prompts)
                empty_events = [
                    event
                    async for event in executor.run_turn(
                        messages, [], "", ExecutorConfig(extra={"reasoning_effort": effort})
                    )
                ]
                assert empty_events == [TurnComplete(response=None)]
                assert executor._clients["effort"].client is initial_client
                assert len(initial_client.prompts) == query_count
                assert len(fake_sdk.created_clients) == 1
                close.assert_not_awaited()
            messages.append(
                {"role": "user", "content": f"question {index}", "session_id": "effort"}
            )
            events = [
                event
                async for event in executor.run_turn(
                    messages, [], "", ExecutorConfig(extra={"reasoning_effort": effort})
                )
            ]
            assert not [event for event in events if isinstance(event, ExecutorError)]
            assert any(isinstance(event, TurnComplete) for event in events)
            client = executor._clients["effort"].client
            assert client.options.effort == effort
            prompt = client.prompts[-1]
            if index == 2:
                assert prompt == "question 2"
            else:
                for previous in range(index):
                    assert f"question {previous}" in prompt
                    assert f"answer {previous}" in prompt
            messages.append({"role": "assistant", "content": f"answer {index}"})

    assert len(fake_sdk.created_clients) == 3
    assert [call.args[0] for call in close.await_args_list] == fake_sdk.created_clients[:2]


def test_tool_call_metadata_marks_only_omnigent_mcp_tools_as_dispatched() -> None:
    """Only the in-process ``omnigent`` MCP server's tools come back for dispatch.

    Claude Code's own tools and other MCP servers' tools run inside the CLI, so
    they are ``internally_executed`` and stay out of dispatch correlation.
    """
    from types import SimpleNamespace

    from omnigent.inner.claude_sdk_executor import _tool_call_metadata

    for name, internal in (
        ("mcp__omnigent__sys_os_shell", False),
        ("Skill", True),
        ("ToolSearch", True),
        ("mcp__github__create_issue", True),
    ):
        metadata = _tool_call_metadata(SimpleNamespace(id="toolu_1", name=name))  # type: ignore[arg-type]
        assert metadata == {"call_id": "toolu_1", "internally_executed": internal}, name


@pytest.mark.parametrize("mode", ["form", "url"])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_inherited_mcp_elicitation_preserves_the_user_verdict(mode, action):
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string", "enum": ["dev", "prod"]}},
    }
    content = {"answer": "prod"} if action == "accept" and mode == "form" else None
    executor = _default_executor()
    handler = AsyncMock(return_value=ElicitationResult(action=action, content=content))
    executor._form_elicitation_handler = handler
    payload = {"mode": mode, "message": "Which environment?"}
    if mode == "form":
        payload["requested_schema"] = schema
    else:
        payload["url"] = "https://auth.example.com/confirm"

    result = await executor._handle_mcp_elicitation(payload)

    elicitation_id, params = handler.await_args.args
    assert elicitation_id.startswith("elicit_claude_mcp_")
    assert params == ElicitationRequestParams(
        mode=mode,
        message=payload["message"],
        requestedSchema=schema if mode == "form" else None,
        url=payload.get("url"),
        policy_name="claude_sdk_mcp_elicitation" if mode == "url" else None,
    )
    assert result == {"action": action, **({"content": content} if content is not None else {})}


@pytest.mark.parametrize("failure", ["unwired", "invalid", "raised", "cancelled"])
async def test_inherited_mcp_elicitation_never_fabricates_an_answer(failure):
    executor = _default_executor()
    handler = AsyncMock(
        side_effect=asyncio.CancelledError() if failure == "cancelled" else RuntimeError()
    )
    if failure != "unwired":
        executor._form_elicitation_handler = handler
    payload = {} if failure == "invalid" else {"message": "Which environment?"}

    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await executor._handle_mcp_elicitation(payload)
    else:
        assert await executor._handle_mcp_elicitation(payload) == {"action": "cancel"}
    if failure in ("unwired", "invalid"):
        handler.assert_not_awaited()


class TestAskUserQuestionHook(unittest.TestCase):
    """The in-process PreToolUse hook that renders AskUserQuestion as a
    clickable form and feeds answers back via ``updatedInput``."""

    def _fake_sdk(self):
        class HookMatcher:
            def __init__(self, matcher=None, timeout=None, hooks=None):
                self.matcher = matcher
                self.timeout = timeout
                self.hooks = hooks

        return SimpleNamespace(HookMatcher=HookMatcher)

    def _aq_matcher(self, options):
        for m in (getattr(options, "hooks", None) or {}).get("PreToolUse", []):
            if getattr(m, "matcher", None) == "AskUserQuestion":
                return m
        return None

    def _make_executor(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        return ClaudeSDKExecutor()

    def test_tool_and_hook_are_enabled_together(self):
        # Exposure and hook install share one predicate: the tool without its
        # intercept would hang on a headless picker.
        cases = [
            ("no-handler", False, True),
            ("no-hook-matcher", True, False),
            ("neither", False, False),
            ("handler-and-hook-matcher", True, True),
        ]
        for name, has_handler, has_hook_matcher in cases:
            with self.subTest(name):
                ex = self._make_executor()
                if has_handler:
                    ex._ask_question_handler = AsyncMock(return_value="unused")
                sdk = self._fake_sdk() if has_hook_matcher else SimpleNamespace()
                opts = SimpleNamespace(hooks=None)
                ex._install_ask_user_question_hook(sdk, opts)
                enabled = has_handler and has_hook_matcher
                self.assertEqual("AskUserQuestion" in ex._base_tools(sdk), enabled)
                self.assertEqual(self._aq_matcher(opts) is not None, enabled)

    def test_registers_matcher_with_long_human_timeout(self):
        from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

        ex = self._make_executor()
        ex._ask_question_handler = AsyncMock(return_value={"answers": {"q1": "a"}})
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        m = self._aq_matcher(opts)
        self.assertIsNotNone(m)
        self.assertEqual(m.timeout, ClaudeSDKExecutor._ASK_QUESTION_HOOK_TIMEOUT_S)

    def test_hook_allows_with_updated_input_on_answers(self):
        ex = self._make_executor()
        tool_input = {"questions": [{"question": "Env?", "options": ["dev", "prod"]}]}
        ex._ask_question_handler = AsyncMock(return_value={**tool_input, "answers": {"q1": "dev"}})
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        cb = self._aq_matcher(opts).hooks[0]
        out = _run(cb({"tool_input": tool_input}, "tuid", {}))
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "allow")
        self.assertEqual(hso["updatedInput"], {**tool_input, "answers": {"q1": "dev"}})
        ex._ask_question_handler.assert_awaited_once_with(tool_input)

    def test_hook_denies_with_handler_reason(self):
        ex = self._make_executor()
        ex._ask_question_handler = AsyncMock(return_value="The user dismissed the question.")
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        cb = self._aq_matcher(opts).hooks[0]
        out = _run(cb({"tool_input": {}}, None, {}))
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertEqual(hso["permissionDecisionReason"], "The user dismissed the question.")

    def test_hook_runs_tool_call_policy_before_asking(self):
        # The PreToolUse allow skips can_use_tool, so a policy DENY must be
        # enforced here and the question never shown.
        from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

        ex = self._make_executor()
        ex._ask_question_handler = AsyncMock(return_value={"answers": {"q1": "a"}})
        ex._policy_evaluator = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_DENY", reason="no questions")
        )
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        cb = self._aq_matcher(opts).hooks[0]
        tool_input = {"questions": [{"question": "Q", "options": ["a"]}]}
        out = _run(cb({"tool_input": tool_input}, None, {}))
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertEqual(hso["permissionDecisionReason"], "no questions")
        ex._policy_evaluator.assert_awaited_once_with(
            "PHASE_TOOL_CALL", {"name": "AskUserQuestion", "arguments": tool_input}
        )
        ex._ask_question_handler.assert_not_awaited()

    def test_hook_denies_on_malformed_payload(self):
        # A non-dict PreToolUse payload can't yield a tool_input, so the hook
        # fails closed with an explicit deny (never falls through) and never
        # invokes the bridge — consistent with the handler-None deny path.
        ex = self._make_executor()
        ex._ask_question_handler = AsyncMock(return_value={"answers": {"q1": "a"}})
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        cb = self._aq_matcher(opts).hooks[0]
        out = _run(cb("not-a-dict", None, {}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        ex._ask_question_handler.assert_not_awaited()

    def test_hook_denies_when_policy_or_handler_raises(self):
        # A raised hook reaches the CLI as "no opinion" and falls back to
        # native handling, so failures must become an explicit deny.
        from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

        allow = PolicyVerdictPayload(action="POLICY_ACTION_ALLOW", reason="")
        cases = [
            ("policy-raises", AsyncMock(side_effect=RuntimeError("policy down")), None),
            ("handler-raises", AsyncMock(return_value=allow), RuntimeError("bridge down")),
        ]
        for name, policy_evaluator, handler_error in cases:
            with self.subTest(name):
                ex = self._make_executor()
                ex._policy_evaluator = policy_evaluator
                ex._ask_question_handler = AsyncMock(
                    side_effect=handler_error, return_value={"answers": {"q1": "a"}}
                )
                opts = SimpleNamespace(hooks=None)
                ex._install_ask_user_question_hook(self._fake_sdk(), opts)
                cb = self._aq_matcher(opts).hooks[0]
                with self.assertLogs("omnigent.inner.claude_sdk_executor", "ERROR"):
                    out = _run(cb({"tool_input": {"questions": []}}, None, {}))
                hso = out["hookSpecificOutput"]
                self.assertEqual(hso["permissionDecision"], "deny")
                self.assertEqual(
                    hso["permissionDecisionReason"],
                    "AskUserQuestion failed in Omnigent; ask in plain text instead.",
                )

    def test_hook_lets_cancellation_propagate(self):
        # Turn cancellation must unwind the hook, not be swallowed as a deny.
        ex = self._make_executor()
        ex._ask_question_handler = AsyncMock(side_effect=asyncio.CancelledError())
        opts = SimpleNamespace(hooks=None)
        ex._install_ask_user_question_hook(self._fake_sdk(), opts)
        cb = self._aq_matcher(opts).hooks[0]
        with self.assertRaises(asyncio.CancelledError):
            _run(cb({"tool_input": {"questions": []}}, None, {}))


@pytest.mark.parametrize("bridge_wired", [False, True], ids=["no-bridge", "bridge"])
async def test_turn_options_expose_ask_user_question_only_with_its_hook(
    bridge_wired: bool,
) -> None:
    # A built turn must expose the tool and install its intercept together:
    # the tool without the hook would hang on a headless picker.
    executor = _default_executor()
    if bridge_wired:
        executor._ask_question_handler = AsyncMock(return_value="unused")

    options = await _turn_options(executor)

    matchers = [m.matcher for m in (options.hooks or {}).get("PreToolUse", [])]
    assert ("AskUserQuestion" in options.tools) is bridge_wired
    assert ("AskUserQuestion" in matchers) is bridge_wired


# The switch matrix, plus strict alone and strict beside an active disable.
_HOOK_CASES = [
    *((active, saved, False) for active in (None, [], ["claude"]) for saved in (False, True)),
    (None, False, True),
    (["claude"], True, True),
]


@pytest.mark.parametrize(
    ("active", "saved", "strict", "hermetic"),
    [*((*case, False) for case in _HOOK_CASES), (None, False, True, True)],
)
async def test_disabled_mcp_settings_launch_hook(
    tmp_path, monkeypatch, active, saved, strict, hermetic
):
    from omnigent.inner.claude_sdk_executor import PreparedClaudeCli
    from tests._helpers.mcp_disabled_servers import (
        isolate_claude_settings,
        launch_activation,
        write_mcp_inheritance,
    )

    active = launch_activation(active)

    from omnigent.mcp_disabled_servers import ServerKey, apply_claude_settings, set_disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    workspace = isolate_claude_settings(monkeypatch, tmp_path / "claude")
    (workspace / ".claude").mkdir()
    (workspace / ".claude/settings.json").write_text(
        json.dumps(
            {
                "allowedMcpServers": [
                    {"serverCommand": ["npx", "server"]}
                    if hermetic
                    else {"serverName": "inherited"}
                ]
            }
        )
    )
    if saved:
        set_disabled(ServerKey("claude", "fixture"), True)
    if strict:
        write_mcp_inheritance({"inherit": False, "allow": ["fixture"]})
    original = ' {"other": true} '
    with (
        patch(
            "omnigent.inner.claude_sdk_executor.prepare_tight_cli_process",
            side_effect=lambda cli_path, **_kwargs: PreparedClaudeCli(cli_path, False),
        ),
        patch(
            "omnigent.inner.claude_sdk_executor._claude_settings_payload", return_value=original
        ),
        patch(
            "omnigent.mcp_disabled_servers.apply_claude_settings", wraps=apply_claude_settings
        ) as hook,
    ):
        options = await _turn_options(
            _default_executor(
                active_harnesses=active,
                cwd=str(workspace),
                skills_filter="none" if hermetic else "all",
            )
        )
    hook.assert_called_once()
    # Strict discovery reads the environment the SDK starts the CLI with.
    actual = dict(hook.call_args.kwargs)
    actual_env = actual.pop("env")
    expected_env = {**os.environ, **options.env}
    assert actual_env.keys() == expected_env.keys()
    assert all(actual_env[key] == value for key, value in expected_env.items())
    assert actual == {
        "executor": "claude-sdk",
        "active_harnesses": active,
        "cwd": str(workspace),
        "setting_sources": [] if hermetic else ("user", "project"),
    }
    expected = {"other": True}
    denied = [{"serverName": "fixture"}] if active and saved else []
    if strict and not hermetic:
        denied.append({"serverName": "inherited"})
    if denied:
        expected["deniedMcpServers"] = denied
    if strict:
        expected["allowedMcpServers"] = [{"serverName": "omnigent"}, {"serverName": "fixture"}]
    if len(expected) > 1:
        assert json.loads(options.settings) == expected
    else:
        assert options.settings is original


@pytest.mark.parametrize(
    "data,expected",
    [
        ({}, ()),
        ({"mcp_servers": None}, ()),
        ({"mcp_servers": "invalid"}, ()),
        ({"mcp_servers": [None, {}, {"name": 1}, {"name": "fixture"}]}, ("fixture",)),
    ],
)
def test_disabled_mcp_init_server_names(data, expected):
    from omnigent.inner.claude_sdk_executor import _init_mcp_server_names

    assert _init_mcp_server_names(data) == expected


@pytest.mark.parametrize("active", [None, ["claude"]])
async def test_disabled_mcp_sdk_init_reports_loaded_server(tmp_path, monkeypatch, caplog, active):
    from claude_agent_sdk.types import SystemMessage as SDKSystemMessage

    from omnigent.mcp_disabled_servers import ServerKey, set_disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    set_disabled(ServerKey("claude", "fixture"), True)

    class FakeSDK(_sdk_types()):
        class ClaudeSDKClient(_SDKClient):
            async def receive_response(self):
                yield SDKSystemMessage(
                    subtype="init",
                    data={"mcp_servers": [{"name": "fixture"}, {"name": "omnigent"}]},
                )

        SystemMessage = SDKSystemMessage

    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=FakeSDK):
        executor = _default_executor(active_harnesses=active)
        try:
            async for _ in executor.run_turn([{"role": "user", "content": "hello"}], [], ""):
                pass
        finally:
            await executor.close()
    assert ("mcp_disabled_server_not_applied server=fixture" in caplog.text) == bool(active)


# ---------------------------------------------------------------------------
# Auto mode's safety check: retry a call denied only because it was unavailable
# ---------------------------------------------------------------------------

_READ_TOOL = {
    "name": "sys_os_read",
    "description": "Read a file",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
}


_DENIAL_REASONS = {
    "unavailable": "Classifier unavailable",
    "stage2_error": "Stage 2 classifier error - blocking based on stage 1 assessment",
    "blocked": "Reads secrets",
}


def _safety_check_sdk(
    *queries: list[str],
    hook_started: asyncio.Event | None = None,
    interrupt: str = "stops",
    hook_first: bool = False,
):
    """A scripted CLI that gates each ``sys_os_read`` call on the next verdict of its query.

    ``"allow"`` runs the call through the Omnigent MCP tool and then the post-tool
    hooks. A denial verdict (see ``_DENIAL_REASONS``) denies it as auto mode does,
    running the ``PermissionDenied`` hooks; the model calls the tool again only when
    one of them answers ``retry``. Unless *interrupt* ``"stops"`` the query, the model
    keeps going after a final denial until its session is closed: ``"fails"`` raises,
    ``"hangs"`` never answers, and ``"breaks"`` fails and the closed stream raises.
    With *hook_first* a denial's hooks run before the turn loop sees the first call
    of each step.
    """
    import claude_agent_sdk as real_sdk

    class _ResultMessage:
        def __init__(self, result):
            self.session_id = "claude-session"
            self.result = result
            self.usage = None

    class FakeSDK(_sdk_types(), _SDKTools):
        AssistantMessage = real_sdk.AssistantMessage
        UserMessage = real_sdk.UserMessage
        ResultMessage = _ResultMessage
        TextBlock = real_sdk.TextBlock
        ThinkingBlock = real_sdk.ThinkingBlock
        ToolUseBlock = real_sdk.ToolUseBlock
        ToolResultBlock = real_sdk.ToolResultBlock
        HookMatcher = real_sdk.HookMatcher
        clients: list = []

        class ClaudeSDKClient(_SDKClient):
            def __init__(self, options, transport=None):
                super().__init__(options, transport)
                self.queries = 0
                self.interrupt_calls = 0
                self.interrupted = asyncio.Event()
                self.disconnected = False
                self.closed_mid_turn = False
                self.refused_calls = 0
                FakeSDK.clients.append(self)

            async def query(self, prompt, session_id="default"):
                self.queries += 1
                self.interrupted.clear()

            async def interrupt(self):
                self.interrupt_calls += 1
                if interrupt == "hangs":
                    await asyncio.Event().wait()
                if interrupt != "stops":
                    raise RuntimeError("interrupt failed")
                self.interrupted.set()

            async def disconnect(self):
                self.disconnected = True

            async def _run_hooks(self, event, payload):
                outputs = []
                for matcher in self.options.hooks.get(event, []):
                    for hook in matcher.hooks:
                        if hook_started is not None and event == "PermissionDenied":
                            hook_started.set()
                        outputs.append(await hook(payload, payload["tool_use_id"], {}))
                return outputs

            async def _denied(self, call_id, arguments, reason):
                outputs = await self._run_hooks(
                    "PermissionDenied",
                    {
                        "hook_event_name": "PermissionDenied",
                        "tool_name": "mcp__omnigent__sys_os_read",
                        "tool_input": arguments,
                        "tool_use_id": call_id,
                        "reason": reason,
                    },
                )
                return any(out.get("hookSpecificOutput", {}).get("retry") for out in outputs)

            async def receive_response(self):
                # The scripted ``sdk.tool`` stores the handler as a class attribute.
                read = vars(type(self.options.mcp_servers["omnigent"]["tools"][0]))["handler"]
                text = "Stopping here."
                for step, verdicts in enumerate(queries[self.queries - 1]):
                    # A tuple is one model step calling the tool several times; the CLI
                    # sends each call as its own message and checks them in turn.
                    verdicts = verdicts if isinstance(verdicts, tuple) else (verdicts,)
                    retry = False
                    for index, verdict in enumerate(verdicts):
                        await asyncio.sleep(0.01)
                        if self.disconnected:
                            self.closed_mid_turn = True
                            if interrupt == "breaks":
                                raise ConnectionError("CLI process closed")
                            return
                        call_id = f"toolu_{self.queries}_{step}_{index}"
                        path = "other.txt" if verdict == "allow_other" else "notes.txt"
                        arguments = {"path": path}
                        message = real_sdk.AssistantMessage(
                            content=[
                                real_sdk.ToolUseBlock(
                                    call_id, "mcp__omnigent__sys_os_read", arguments
                                )
                            ],
                            model="claude-test",
                            message_id=f"msg_{self.queries}_{step}",
                        )
                        denied = not verdict.startswith("allow")
                        first_hook = hook_first and index == 0
                        if denied and first_hook:
                            retry = (
                                await self._denied(call_id, arguments, _DENIAL_REASONS[verdict])
                                or retry
                            )
                        yield message
                        if not denied:
                            pre_tool = await self._run_hooks(
                                "PreToolUse",
                                {
                                    "tool_name": "mcp__omnigent__sys_os_read",
                                    "tool_input": arguments,
                                    "tool_use_id": call_id,
                                },
                            )
                            refusal = next(
                                (
                                    out["hookSpecificOutput"]["permissionDecisionReason"]
                                    for out in pre_tool
                                    if out.get("hookSpecificOutput", {}).get("permissionDecision")
                                    == "deny"
                                ),
                                None,
                            )
                            if refusal is not None:
                                self.refused_calls += 1
                                yield real_sdk.UserMessage(
                                    content=[real_sdk.ToolResultBlock(call_id, refusal, True)]
                                )
                                continue
                            output = await read(arguments)
                            failed = bool(output.get("is_error"))
                            await self._run_hooks(
                                "PostToolUseFailure" if failed else "PostToolUse",
                                {
                                    "tool_name": "mcp__omnigent__sys_os_read",
                                    "tool_input": arguments,
                                    "tool_use_id": call_id,
                                },
                            )
                            yield real_sdk.UserMessage(
                                content=[
                                    real_sdk.ToolResultBlock(call_id, output["content"], failed)
                                ]
                            )
                            text = "The file says hello."
                            continue
                        reason = _DENIAL_REASONS[verdict]
                        if not first_hook:
                            retry = await self._denied(call_id, arguments, reason) or retry
                        yield real_sdk.UserMessage(
                            content=[real_sdk.ToolResultBlock(call_id, f"Denied: {reason}", True)]
                        )
                        text = "Stopping here."
                    stopped = text == "Stopping here." and not retry
                    if self.interrupted.is_set() or (stopped and interrupt == "stops"):
                        break
                if self.disconnected:
                    return
                if not self.interrupted.is_set():
                    yield real_sdk.AssistantMessage(
                        content=[real_sdk.TextBlock(text)], model="claude-test"
                    )
                yield _ResultMessage(None)

    return FakeSDK


def _safety_check_executor(max_retries=2, backoff_base_s=0.001):
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.spec.types import RetryPolicy

    executor = ClaudeSDKExecutor(
        permission_mode="auto",
        retry_policy=RetryPolicy(
            max_retries=max_retries, backoff_base_s=backoff_base_s, jitter=False
        ),
    )
    executor._tool_executor = AsyncMock(return_value={"content": "hello"})
    executor._tool_retry_notifier = Mock()
    return executor


async def _safety_check_turns(executor, fake_sdk, turns=1):
    """Run *turns* turns of one session, returning each turn's events."""
    history = []
    results = []
    with patch("omnigent.inner.claude_sdk_executor._ensure_sdk", return_value=fake_sdk):
        try:
            for _ in range(turns):
                history.append({"role": "user", "content": "Read notes.txt", "session_id": "s"})
                results.append(
                    [event async for event in executor.run_turn(list(history), [_READ_TOOL], "")]
                )
        finally:
            await asyncio.gather(*executor._cancel_close_tasks)
            await executor.close()
    return results


async def _safety_check_turn(executor, fake_sdk):
    [events] = await _safety_check_turns(executor, fake_sdk)
    return events


@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize("denial", ["unavailable", "stage2_error"])
async def test_unavailable_safety_check_is_retried_and_the_call_runs_once(denial) -> None:
    executor = _safety_check_executor()
    fake_sdk = _safety_check_sdk([denial, "allow"])

    events = await _safety_check_turn(executor, fake_sdk)

    executor._tool_executor.assert_awaited_once_with("sys_os_read", {"path": "notes.txt"})
    executor._tool_retry_notifier.assert_called_once()
    tool_name, attempt, max_attempts, _delay, code, message = (
        executor._tool_retry_notifier.call_args.args
    )
    assert (tool_name, attempt, max_attempts, code) == (
        "mcp__omnigent__sys_os_read",
        2,
        3,
        "safety_check_unavailable",
    )
    assert "safety check" in message
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "The file says hello."
    assert fake_sdk.clients[0].interrupt_calls == 0


@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_safety_check_retries_reset_once_the_check_answers() -> None:
    # Within a query: the denied tool running again restores the retry budget.
    executor = _safety_check_executor(max_retries=1)
    fake_sdk = _safety_check_sdk(["unavailable", "allow", "unavailable", "allow"])
    events = await _safety_check_turn(executor, fake_sdk)
    assert isinstance(events[-1], TurnComplete)
    assert executor._tool_executor.await_count == 2
    assert executor._tool_retry_notifier.call_count == 2

    # A retried call that ran counts even when the tool itself reported an error.
    executor = _safety_check_executor(max_retries=1)
    executor._tool_executor.side_effect = [{"error": "disk busy"}, {"content": "hello"}]
    fake_sdk = _safety_check_sdk(["unavailable", "allow", "unavailable", "allow"])
    events = await _safety_check_turn(executor, fake_sdk)
    assert isinstance(events[-1], TurnComplete)
    assert executor._tool_executor.await_count == 2

    # Another call running proves nothing about the denied one.
    executor = _safety_check_executor(max_retries=1)
    fake_sdk = _safety_check_sdk(["unavailable", "allow_other", "unavailable"])
    events = await _safety_check_turn(executor, fake_sdk)
    assert isinstance(events[-1], ExecutorError)
    executor._tool_executor.assert_awaited_once_with("sys_os_read", {"path": "other.txt"})

    # Across queries: the next turn starts with a fresh budget.
    executor = _safety_check_executor(max_retries=1)
    fake_sdk = _safety_check_sdk(["unavailable", "blocked"], ["unavailable", "allow"])
    first, second = await _safety_check_turns(executor, fake_sdk, turns=2)
    assert isinstance(first[-1], TurnComplete)
    assert isinstance(second[-1], TurnComplete)
    executor._tool_executor.assert_awaited_once()


@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize("interrupt", ["stops", "fails", "hangs", "breaks"])
async def test_exhausted_safety_check_retries_stop_the_turn_with_an_explanation(
    interrupt, monkeypatch
) -> None:
    from omnigent.inner.claude_sdk_executor import CLAUDE_SAFETY_CHECK_UNAVAILABLE_CODE

    monkeypatch.setattr("omnigent.inner.claude_sdk_executor._INTERRUPT_TIMEOUT_SECONDS", 0.05)
    executor = _safety_check_executor(max_retries=2)
    # Unless the interrupt stops it, the model keeps calling tools after the last denial.
    fake_sdk = _safety_check_sdk(["unavailable"] * 3 + ["allow"] * 10, interrupt=interrupt)
    # Closing a client from another task force-closes it.
    executor._force_close_client = AsyncMock(
        side_effect=lambda client: setattr(client, "disconnected", True)
    )

    events = await _safety_check_turn(executor, fake_sdk)

    executor._tool_executor.assert_not_awaited()
    assert executor._tool_retry_notifier.call_count == 2
    client = fake_sdk.clients[0]
    assert client.interrupt_calls == 1
    # A query the interrupt could not stop is ended by closing its session, and
    # no tool starts before that.
    assert client.closed_mid_turn is (interrupt != "stops")
    assert (client.refused_calls > 0) is (interrupt == "hangs")
    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert error.code == CLAUDE_SAFETY_CHECK_UNAVAILABLE_CODE
    assert "after 2 retries" in error.message
    assert "mcp__omnigent__sys_os_read did not run" in error.message
    # The denial's advice to switch to read-only tools does not apply here.
    assert "read-only Omnigent tools need the same check" in error.message
    assert "retry" in error.remediation
    assert error.preserve_session


@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_safety_check_policy_denial_is_final() -> None:
    executor = _safety_check_executor()
    fake_sdk = _safety_check_sdk(["blocked", "allow"])

    events = await _safety_check_turn(executor, fake_sdk)

    executor._tool_executor.assert_not_awaited()
    executor._tool_retry_notifier.assert_not_called()
    assert fake_sdk.clients[0].interrupt_calls == 0
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Stopping here."


@pytest.mark.usefixtures("scripted_sdk_cli")
async def test_interrupt_during_safety_check_backoff_cancels_the_retry() -> None:
    executor = _safety_check_executor(max_retries=3, backoff_base_s=600.0)
    hook_started = asyncio.Event()
    fake_sdk = _safety_check_sdk(["unavailable", "allow"], hook_started=hook_started)

    turn = asyncio.create_task(_safety_check_turn(executor, fake_sdk))
    await asyncio.wait_for(hook_started.wait(), timeout=5)
    await asyncio.sleep(0)
    assert await executor.interrupt_session("s")
    events = await asyncio.wait_for(turn, timeout=5)

    executor._tool_executor.assert_not_awaited()
    executor._tool_retry_notifier.assert_called_once()
    assert isinstance(events[-1], TurnCancelled)


async def test_parallel_safety_check_denials_share_one_retry_round() -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import _ClaudeClientState

    executor = _safety_check_executor(max_retries=1, backoff_base_s=0.05)
    options = sdk.ClaudeAgentOptions()
    executor._clients["s"] = _ClaudeClientState(
        client=SimpleNamespace(options=options, interrupt=AsyncMock()), model=None
    )
    executor._install_safety_check_retry_hook(sdk, options, "s")
    hook = options.hooks["PermissionDenied"][0].hooks[0]

    def denial(call_id):
        payload = {"tool_name": "mcp__omnigent__sys_os_read", "reason": "Classifier unavailable"}
        return hook(payload, call_id, {"signal": None})

    outputs = await asyncio.gather(denial("toolu_a"), denial("toolu_b"))

    retry = {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True}}
    assert outputs == [retry, retry]
    executor._tool_retry_notifier.assert_called_once()
    assert executor._clients["s"].safety_check_retries == 1
    # A denial after the round's backoff, from a step the stream has not shown yet,
    # starts a new round rather than joining the finished one for free.
    assert await denial("toolu_c") == {}
    assert executor._clients["s"].safety_check_failure is not None


@pytest.mark.usefixtures("scripted_sdk_cli")
@pytest.mark.parametrize("hook_first", [False, True])
async def test_calls_denied_in_turn_within_one_step_share_one_retry_round(hook_first) -> None:
    executor = _safety_check_executor(max_retries=1)
    fake_sdk = _safety_check_sdk(
        [("unavailable", "unavailable"), ("allow", "allow")], hook_first=hook_first
    )

    events = await _safety_check_turn(executor, fake_sdk)

    executor._tool_retry_notifier.assert_called_once()
    assert executor._tool_executor.await_count == 2
    assert isinstance(events[-1], TurnComplete)


async def test_tool_calls_are_refused_once_the_query_is_stopped() -> None:
    from omnigent.inner.claude_sdk_executor import _ClaudeClientState

    executor = _safety_check_executor()
    options = object()
    run_tool = executor._query_tool_executor("s", [options])
    state = _ClaudeClientState(client=SimpleNamespace(options=options), model=None)
    executor._clients["s"] = state

    assert await run_tool("sys_os_read", {"path": "a"}) == {"content": "hello"}
    state.safety_check_failure = "stopped"
    assert await run_tool("sys_os_read", {"path": "a"}) == {"error": "stopped", "blocked": True}
    # A closed session's CLI may not run tools either.
    del executor._clients["s"]
    assert (await run_tool("sys_os_read", {"path": "a"}))["blocked"]
    executor._tool_executor.assert_awaited_once()


async def test_safety_check_retry_hook_is_only_installed_in_auto_mode() -> None:
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    for mode, installed in (("auto", True), ("default", False), ("bypassPermissions", False)):
        options = sdk.ClaudeAgentOptions()
        ClaudeSDKExecutor(permission_mode=mode)._install_safety_check_retry_hook(sdk, options, "s")
        assert bool((options.hooks or {}).get("PermissionDenied")) is installed


@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_inherited_mcp_url_consent_reaches_turn_event_and_returns(action):
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import ElicitationResult

    executor = _default_executor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    queue = asyncio.Queue()
    ctx = TurnContext("resp_url", queue, asyncio.Event())
    adapter._current_ctx = ctx
    executor._form_elicitation_handler = adapter._stable_form_elicitation_handler
    task = asyncio.create_task(
        executor._handle_mcp_elicitation(
            {"mode": "url", "message": "Authorize", "url": "https://example.com/authorize"}
        )
    )
    event = await asyncio.wait_for(queue.get(), 5)
    assert event.params.policy_name == "claude_sdk_mcp_elicitation"
    assert event.params.mode == "url"
    assert event.params.url == "https://example.com/authorize"
    ctx._pending_elicitations[event.elicitation_id].set_result(ElicitationResult(action=action))
    assert await asyncio.wait_for(task, 5) == {"action": action}
    resolved = await asyncio.wait_for(queue.get(), 5)
    assert resolved.elicitation_id == event.elicitation_id
    assert resolved.action == action


_GATED_SHELL_SWITCH = "OMNIGENT_CLAUDE_SDK_GATED_SHELL_VIA_OS_TOOL_ENABLED"


def _executor_with_policy(policy_evaluator: object | None) -> ClaudeSDKExecutor:
    executor = ClaudeSDKExecutor.__new__(ClaudeSDKExecutor)
    if policy_evaluator is not None:
        executor._policy_evaluator = policy_evaluator  # type: ignore[attr-defined]
    return executor


@pytest.mark.parametrize(
    ("switch", "has_policy", "expected"),
    [
        ("1", True, True),
        ("1", False, False),
        ("", True, False),
        ("0", True, False),
        (None, True, False),
    ],
)
def test_gated_shell_via_os_tool_needs_the_opt_in_and_a_policy(
    monkeypatch: pytest.MonkeyPatch, switch: str | None, has_policy: bool, expected: bool
) -> None:
    if switch is None:
        monkeypatch.delenv(_GATED_SHELL_SWITCH, raising=False)
    else:
        monkeypatch.setenv(_GATED_SHELL_SWITCH, switch)
    executor = _executor_with_policy(object() if has_policy else None)
    assert executor._gated_shell_via_os_tool() is expected


def test_gated_shell_switch_set_on_the_host_reaches_the_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.host.connect import _build_runner_env

    runner_env = _build_runner_env(
        {_GATED_SHELL_SWITCH: "1"},
        server_url="https://example.com",
        runner_id="runner_gated_shell",
        binding_token="binding-token",
        workspace="/tmp/workspace",
        parent_pid=123,
    )
    monkeypatch.setattr(os, "environ", runner_env)
    assert _executor_with_policy(object())._gated_shell_via_os_tool() is True


@pytest.mark.asyncio
async def test_backlog_notice_is_transient_turn_context(tmp_path, monkeypatch) -> None:
    from omnigent.factory.backlog import RECOVERY_GUIDANCE
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.native_attachments import framework_text_notice_block

    original = [{"type": "input_text", "text": "Read the waiting ticket"}]
    model_context = []
    model_input = []
    fake_sdk = _make_recovery_fake_sdk()

    class ContextClient(fake_sdk.ClaudeSDKClient):
        async def query(self, prompt, session_id="default"):
            if isinstance(prompt, str):
                model_input.append({"type": "text", "text": prompt})
            else:
                async for message in prompt:
                    model_input.extend(message["message"]["content"])
            for matcher in self.options.hooks["UserPromptSubmit"]:
                for callback in matcher.hooks:
                    output = await callback({"prompt": prompt}, None, {})
                    model_context.append(
                        output.get("hookSpecificOutput", {}).get("additionalContext", "")
                    )

    monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", ContextClient)
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o700)
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", str(cli))
    executor = ClaudeSDKExecutor(
        os_env=OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    )
    try:
        events = [
            event
            async for event in executor.run_turn(
                [
                    {
                        "role": "user",
                        "content": [
                            {
                                **framework_text_notice_block(RECOVERY_GUIDANCE),
                                "context_id": "context_example",
                            },
                            *original,
                        ],
                    }
                ],
                [],
                "",
            )
        ]
        complete = next(event for event in events if isinstance(event, TurnComplete))
        assert complete.framework_context_injected is True
        assert complete.framework_context_ids == ["context_example"]
        assert RECOVERY_GUIDANCE in "\n".join(model_context)
        assert model_input == [{"type": "text", "text": "Read the waiting ticket"}]
    finally:
        await executor.close()


@pytest.mark.parametrize(
    "failed_delivery", [False, True, "exception", "cancelled", "resolved_before_ack"]
)
async def test_parent_answer_reaches_sdk_question_hook(
    db_uri: str, failed_delivery: bool | str, record_property
) -> None:
    from omnigent.harness_plugins import harness_capabilities
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import ElicitationRequestEvent, ElicitationResolvedEvent
    from tests._helpers.child_questions import question_family
    from tests._helpers.statements import is_write_statement, recorded_statements

    executor = ClaudeSDKExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    child_app = adapter.build()
    assert harness_capabilities()["claude-sdk"].as_dict()["parent_answerable_questions"] is True
    answer_gate = asyncio.Event()
    answer_ack_gate = asyncio.Event()
    delivery_failed = failed_delivery not in (False, "resolved_before_ack")
    async with question_family(
        db_uri,
        "claude-sdk",
        child_app=child_app,
        answer_statuses=[503] if failed_delivery is True else [],
        answer_gate=answer_gate,
        answer_ack_gate=answer_ack_gate if failed_delivery == "resolved_before_ack" else None,
        answer_errors=[RuntimeError("Runner forward failed")]
        if failed_delivery == "exception"
        else [],
    ) as family:
        child_app.state.conversation_id = family.child_id
        queue = asyncio.Queue()
        turn = TurnContext("response", queue, asyncio.Event(), family.child_id)
        adapter._current_ctx = turn
        adapter._in_flight[turn.response_id] = turn
        executor._ask_question_handler = adapter._stable_ask_question_handler
        options = SimpleNamespace(hooks=None)
        hooks = TestAskUserQuestionHook()
        executor._install_ask_user_question_hook(hooks._fake_sdk(), options)
        callback = hooks._aq_matcher(options).hooks[0]
        request = asyncio.create_task(
            callback(
                {"tool_input": {"questions": [{"question": "Color?", "options": ["Blue"]}]}},
                None,
                {},
            )
        )
        try:
            event = await asyncio.wait_for(queue.get(), 3)
            assert isinstance(event, ElicitationRequestEvent)
            await family.offer(event.model_dump(), "claude-sdk")
            answering = asyncio.create_task(family.answer())
            try:
                await asyncio.wait_for(family.answer_started.wait(), 3)
                deliveries_before = len(family.answer_deliveries)
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    response = await family.client.post(
                        f"/v1/sessions/{family.child_id}/elicitations/{event.elicitation_id}/resolve",
                        json={"action": "accept", "content": {"Color?": "Green"}},
                    )
                assert response.status_code == 409, response.text
                assert response.headers["retry-after"] == "2"
                error = response.json()["error"]
                assert error["code"] == "parent_answer_in_flight" and error["retryable"] is True
                assert "retry" in error["message"].lower()
                assert len(family.answer_deliveries) == deliveries_before
                assert not [sql for sql in statements if is_write_statement(sql)]
                assert not request.done()
                if failed_delivery == "exception":
                    answer_gate.set()
                    with pytest.raises(RuntimeError, match="Runner forward failed"):
                        await answering
                elif failed_delivery == "cancelled":
                    answering.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await answering
                else:
                    answer_gate.set()
                    if failed_delivery == "resolved_before_ack":
                        from omnigent.runtime import session_stream

                        resolution = await asyncio.wait_for(queue.get(), 3)
                        assert isinstance(resolution, ElicitationResolvedEvent)
                        session_stream.publish(family.child_id, resolution.model_dump())
                        started = asyncio.get_running_loop().time()
                        competing = await asyncio.wait_for(
                            family.client.post(
                                f"/v1/sessions/{family.child_id}/elicitations/{event.elicitation_id}/resolve",
                                json={"action": "accept", "content": {"Color?": "Green"}},
                            ),
                            3,
                        )
                        record_property(
                            "before_ack_seconds", asyncio.get_running_loop().time() - started
                        )
                        assert competing.status_code == 409, competing.text
                        assert competing.json()["error"]["code"] == "parent_answer_in_flight"
                        assert not answering.done()
                        assert len(family.answer_deliveries) == deliveries_before
                        answer_ack_gate.set()
                    assert await answering == (
                        {"error": "delivery_failed"} if delivery_failed else {"status": "answered"}
                    )
            finally:
                answer_gate.set()
                answer_ack_gate.set()
                await asyncio.gather(answering, return_exceptions=True)
            if delivery_failed:
                from omnigent.runtime import pending_elicitations

                assert not request.done()
                for session_id in (family.child_id, family.parent_id):
                    pending = pending_elicitations.lookup(
                        event.elicitation_id, conversation_id=session_id
                    )
                    assert pending is not None
                    assert (
                        pending[1]["params"]["ask_user_question"]
                        == event.params.model_dump()["ask_user_question"]
                    )
                    assert "assigned_parent" not in pending[1]["params"]
                family.flags[0] = False
                response = await family.client.post(
                    f"/v1/sessions/{family.child_id}/elicitations/{event.elicitation_id}/resolve",
                    json={"action": "accept", "content": {"Color?": "Green"}},
                )
                assert response.status_code == 202, response.text
                assert len(family.deliveries) == 1
            else:
                response = await family.client.get(
                    f"/v1/sessions/{family.child_id}/elicitations/{event.elicitation_id}"
                )
                assert response.json()["status"] == "resolved"
                if failed_delivery == "resolved_before_ack":
                    started = asyncio.get_running_loop().time()
                    after_ack = await asyncio.wait_for(
                        family.client.post(
                            f"/v1/sessions/{family.child_id}/elicitations/{event.elicitation_id}/resolve",
                            json={"action": "accept", "content": {"Color?": "Green"}},
                        ),
                        3,
                    )
                    record_property(
                        "after_ack_seconds", asyncio.get_running_loop().time() - started
                    )
                    assert after_ack.status_code == 202, after_ack.text
                    assert after_ack.json() == {"queued": False}
            result = await asyncio.wait_for(request, 3)
            assert result["hookSpecificOutput"]["updatedInput"]["answers"] == {
                "Color?": "Green" if delivery_failed else "Blue"
            }
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
