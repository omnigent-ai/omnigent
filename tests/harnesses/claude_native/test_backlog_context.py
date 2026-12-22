"""Factory recovery context travels beside a Claude Code prompt."""

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.factory.backlog import RECOVERY_GUIDANCE, RoleBacklog
from omnigent.harnesses.claude_native import bridge, hook
from omnigent.inner.claude_native_executor import ClaudeNativeExecutor
from omnigent.inner.executor import TurnComplete
from omnigent.inner.native_attachments import framework_notices
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.harnesses.claude_native.test_claude_native_bridge import _composer_pane


@pytest.mark.parametrize("consume_context", [True, False], ids=["consumed", "mismatched"])
@pytest.mark.asyncio
async def test_backlog_notice_preserves_the_native_prompt(
    tmp_path, db_uri, monkeypatch, consume_context
):
    """The real prompt hook supplies context without changing saved or terminal text."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    original = [{"type": "input_text", "text": "Read the waiting ticket"}]
    store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_user",
                data=MessageData(role="user", content=original),
            )
        ],
    )
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path)
    bridge.write_tmux_target(
        tmp_path, socket_path=tmp_path / "tmux.sock", tmux_target="claude:0.0"
    )
    terminal = SimpleNamespace(pane=_composer_pane(), text="")
    model_context = []

    def terminal_command(command, **kwargs):
        if "capture-pane" in command:
            return SimpleNamespace(returncode=0, stdout=terminal.pane, stderr="")
        if "load-buffer" in command:
            terminal.text = Path(command[-1]).read_text()
        if "paste-buffer" in command:
            terminal.pane = _composer_pane(terminal.text)
        if command[-1] == "Enter":
            prompt = terminal.text if consume_context else "Different prompt"
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": prompt})))
            with redirect_stdout(io.StringIO()) as hook_output:
                assert hook.main(["framework-context", "--bridge-dir", str(tmp_path)]) == 0
            output = hook_output.getvalue()
            model_context.append(
                json.loads(output)["hookSpecificOutput"]["additionalContext"] if output else ""
            )
            terminal.pane = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", terminal_command)
    executor = ClaudeNativeExecutor(bridge_dir=tmp_path)
    conversation = replace(
        conversation,
        project_id="project_example",
        labels={PROJECT_IDENTITY_LABEL_KEY: "role_example"},
    )
    backlog = RoleBacklog()
    backlog.enabled = lambda: True
    backlog.observe(
        conversation.project_id,
        "stalled_work",
        conversation.id,
        "generation",
        True,
        conversation.created_at,
    )
    content = await backlog.content(conversation, original, (), "claude-native")
    events = [
        event async for event in executor.run_turn([{"role": "user", "content": content}], [], "")
    ]
    complete = next(event for event in events if isinstance(event, TurnComplete))
    backlog.delivered(
        conversation, content, context_injected=complete.framework_context_injected is True
    )
    assert all(note.accepted_at > 0 for note in backlog.notes.values())
    assert all(not stall.noted_at for stall in backlog.stalls.values())
    assert complete.framework_context_injected is None
    expected = framework_notices(content)[0] if consume_context else ""
    assert model_context == [expected]
    assert (tmp_path / bridge.CLAUDE_FRAMEWORK_CONTEXT_FILE).exists() is (not consume_context)
    if consume_context:
        assert RECOVERY_GUIDANCE in model_context[0]
    assert terminal.text == "Read the waiting ticket"
    assert store.list_items(conversation.id).data[0].data.content == original

    # Live prompts are queued by Claude; a written notice cannot be paired safely.
    assert await executor.enqueue_session_message(conversation.id, content)
    assert model_context == [expected, ""]
    assert terminal.text == "Read the waiting ticket"
    assert store.list_items(conversation.id).data[0].data.content == original
