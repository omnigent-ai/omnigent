"""Guards hidden Claude updates across delivery failures, restarts, rotation and relaunch."""

import io
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge, hook
from omnigent.runner import create_runner_app
from omnigent.runner import session_instructions as instructions
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_instructions_refresh import refresh_only
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.terminals import TerminalRegistry
from tests._helpers.native_bridge import isolate_native_bridge_roots
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
from tests.runner.helpers import make_test_terminal_instance


@pytest.mark.parametrize(
    "mode",
    [
        "edit",
        "undelivered",
        "restart",
        "clear",
        "relaunch",
        "delete",
        "revert",
        "revert-after-consumed",
        "replace",
        "clear-missing",
    ],
)
async def test_hidden_update_lifecycle(
    app: Any, db_uri: str, tmp_path: Any, monkeypatch: Any, capsys: Any, mode: str
) -> None:
    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    monkeypatch.setattr("omnigent.harnesses.devin_native.bridge._BRIDGE_ROOT", tmp_path / "devin")
    monkeypatch.setattr(instructions, "_latest", {})
    monkeypatch.setattr(instructions, "_given", {}, raising=False)
    monkeypatch.setattr(instructions, "_pending", {}, raising=False)
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation(agent_id="a" * 32).id
    bridge_id = session_id
    bridge_dir = bridge.prepare_bridge_dir(session_id, workspace=tmp_path)
    terminal = _ScriptedHarnessClient([])
    registry = SessionResourceRegistry(terminal_registry=TerminalRegistry())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server.example.com"
    ) as server:
        runner = create_runner_app(
            process_manager=_FakeProcessManager(terminal),
            server_client=server,
            resource_registry=registry,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=refresh_only(runner)),
            base_url="http://runner.example.com",
        ) as client:

            def context(phase: str) -> str:
                monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
                capsys.readouterr()
                assert hook.main([phase, "--bridge-dir", str(bridge_dir)]) == 0
                output = capsys.readouterr().out
                return (
                    json.loads(output)["hookSpecificOutput"]["additionalContext"] if output else ""
                )

            async def turn(failed: bool = False, cancelled: bool = False) -> None:
                outcome = "failed" if failed else "cancelled" if cancelled else "completed"
                response = {"id": "response", "status": outcome}
                if failed:
                    response["error"] = {"message": "Not submitted.", "undelivered": True}
                terminal._sse_frames = [
                    _sse({"type": "response.created", "response": {"id": "response"}}),
                    _sse({"type": f"response.{outcome}", "response": response}),
                ]
                result = await client.post(
                    f"/v1/sessions/{session_id}/events?stream=true",
                    json={
                        "type": "message",
                        "role": "user",
                        "harness": "claude-native",
                        "harness_override": "claude-native",
                        "content": [{"type": "input_text", "text": "Continue."}],
                    },
                )
                assert result.status_code == 200 and f"response.{outcome}" in result.text
                assert terminal.posted_bodies[-1]["content"] == [
                    {"type": "input_text", "text": "Continue."}
                ]

            instructions.remember_session_instructions(session_id, "Old mandate.")
            instructions.remember_given_instructions(session_id, "Old mandate.")
            if mode in {"clear", "clear-missing"}:
                registry.terminal_registry._by_conversation[session_id] = {
                    ("claude", "main"): make_test_terminal_instance("claude", "main", tmp_path)
                }
                registry._terminal_roles[(session_id, "terminal_claude_main")] = "claude-native"
                target = store.create_conversation(
                    agent_id="a" * 32, labels={bridge.BRIDGE_ID_LABEL_KEY: bridge_id}
                ).id
                moved = await client.post(
                    f"/v1/sessions/{session_id}/resources/terminals/terminal_claude_main/transfer",
                    json={"target_session_id": target},
                )
                assert moved.status_code == 200
                session_id = target
                bridge.write_active_session_id(bridge_dir, target)
                if mode == "clear-missing":
                    await turn()
                    assert context("instructions-update") == context("startup-context") == ""
                    return
            refreshed = await client.post(
                f"/v1/sessions/{session_id}/instructions",
                json={"session_instructions": "New mandate. 日本語 <guidance>✓</guidance>"},
            )
            assert refreshed.status_code == 200
            if mode in {"restart", "relaunch"}:
                if mode == "restart":
                    instructions._given.clear()
                    await turn()
                    assert context("instructions-update") == ""
                    assert session_id not in instructions._given
                else:
                    await turn(failed=True)
                bridge.prepare_bridge_dir(session_id, bridge_id=bridge_id, workspace=tmp_path)
                instructions.remember_given_instructions(
                    session_id, instructions.latest_session_instructions(session_id)
                )
                assert context("instructions-update") == context("startup-context") == ""
                refreshed = await client.post(
                    f"/v1/sessions/{session_id}/instructions",
                    json={"session_instructions": "Newest mandate."},
                )
                assert refreshed.status_code == 200
            if mode in {"revert", "revert-after-consumed"}:
                if mode == "revert-after-consumed":
                    stream = terminal.stream

                    def consume_before_cancel(*args: Any, **kwargs: Any) -> Any:
                        assert "New mandate." in context("instructions-update")
                        return stream(*args, **kwargs)

                    with monkeypatch.context() as cancelled_turn:
                        cancelled_turn.setattr(terminal, "stream", consume_before_cancel)
                        await turn(cancelled=True)
                else:
                    await turn(failed=True)
                assert instructions._given[session_id] == "Old mandate."
                reverted = await client.post(
                    f"/v1/sessions/{session_id}/instructions",
                    json={"session_instructions": "Old mandate."},
                )
                assert reverted.status_code == 200
                await turn()
                notice = context("instructions-update")
                assert "Old mandate." in notice and "New mandate." not in notice
                assert session_id not in instructions._pending
                assert context("instructions-update") == ""
                startup = context("startup-context")
                assert "Old mandate." in startup and "New mandate." not in startup
                return
            if mode == "undelivered":
                await turn(failed=True)
                assert instructions.session_instructions_update(session_id) is not None
            await turn()
            expected = "Newest mandate." if mode in {"restart", "relaunch"} else "New mandate."
            if mode == "replace":
                read_text = Path.read_text

                def replace_after_read(path: Path, *args: Any, **kwargs: Any) -> str:
                    text = read_text(path, *args, **kwargs)
                    if path.name.startswith(bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE):
                        bridge.write_instructions_update(bridge_dir, "Replacement guidance.")
                    return text

                with monkeypatch.context() as race:
                    race.setattr(Path, "read_text", replace_after_read)
                    assert expected in context("instructions-update")
                assert "Replacement guidance." in context("instructions-update")
            else:
                assert expected in context("instructions-update")
            assert context("instructions-update") == ""
            assert expected in context("startup-context")
            assert expected in context("startup-context")
            assert instructions.session_instructions_update(session_id) is None
            await turn()
            assert context("instructions-update") == ""
            if mode == "delete":
                deleted = await client.delete(f"/v1/sessions/{session_id}")
                assert deleted.status_code == 200
                assert session_id not in instructions._given
                assert instructions.latest_session_instructions(session_id) is None
