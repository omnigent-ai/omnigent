"""Guards hidden Claude updates across delivery failures, restarts, rotation and relaunch."""

import asyncio
import contextlib
import gc
import io
import json
import os
import sys
import threading
import traceback
import types
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge, hook
from omnigent.inner.datamodel import TerminalEnvSpec
from omnigent.runner import create_runner_app
from omnigent.runner import session_instructions as instructions
from omnigent.runner.native.orchestration import _native_startup_instructions
from omnigent.runner.resource_registry import CLAUDE_NATIVE_TERMINAL_ROLE, SessionResourceRegistry
from omnigent.runner.session_instructions_refresh import refresh_only
from omnigent.runtime.project_instructions_notice import (
    PROJECT_INSTRUCTIONS_REMOVED_NOTICE,
    PROJECT_INSTRUCTIONS_SESSION_START_NOTICE,
    PROJECT_INSTRUCTIONS_UPDATED_NOTICE,
    SAVED_OUTPUT_PREVIEW_NOTICE,
    compose_project_instructions_update,
    deliver_claude_instructions_update,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.terminals import TerminalRegistry
from tests._helpers.native_bridge import isolate_native_bridge_roots
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
from tests.runner.helpers import make_test_terminal_instance


def _where_work_waits() -> str:
    """Name each suspended coroutine in repo code and each thread's innermost lines."""
    root = Path(__file__).resolve().parents[2]

    def place(frame: Any) -> str:
        path = Path(frame.f_code.co_filename)
        name = path.relative_to(root) if path.is_relative_to(root) else path.name
        return f"{name}:{frame.f_lineno} {frame.f_code.co_name}"

    frames = (
        getattr(work, "cr_frame", None) or getattr(work, "ag_frame", None)
        for work in gc.get_objects()
        # An exact type check, since isinstance on a dead weakref proxy raises.
        if type(work) in (types.CoroutineType, types.AsyncGeneratorType)
    )
    suspended = sorted(
        place(frame)
        for frame in frames
        if frame is not None
        and Path(frame.f_code.co_filename).is_relative_to(root)
        and ".venv" not in Path(frame.f_code.co_filename).parts
    )
    threads = [
        " < ".join(place(entry) for entry, _ in list(traceback.walk_stack(frame))[:6])
        for frame in sys._current_frames().values()
    ]
    return "\n".join(["suspended:", *suspended, "threads:", *threads])


@pytest.mark.parametrize(
    "notice",
    [
        PROJECT_INSTRUCTIONS_UPDATED_NOTICE,
        PROJECT_INSTRUCTIONS_REMOVED_NOTICE,
        PROJECT_INSTRUCTIONS_SESSION_START_NOTICE,
    ],
    ids=["update", "removal", "session-start"],
)
def test_instruction_notices_preserve_the_rest_of_the_context(notice: str) -> None:
    assert "still applies" in notice
    assert "your system prompt and launch context" in notice
    assert SAVED_OUTPUT_PREVIEW_NOTICE in notice


def test_instruction_notices_only_change_previously_supplied_guidance() -> None:
    notice = PROJECT_INSTRUCTIONS_REMOVED_NOTICE.lower()
    assert "guidance omnigent supplied earlier, at launch or in a later notice" in notice
    assert "no longer applies" in notice
    for term in ("mandate", "charter", "persona", "project instructions"):
        assert term not in notice
    assert (
        "replaces only the matching guidance Omnigent supplied earlier"
        in PROJECT_INSTRUCTIONS_UPDATED_NOTICE
    )


def test_session_start_notice_only_replaces_previously_supplied_guidance() -> None:
    notice = PROJECT_INSTRUCTIONS_SESSION_START_NOTICE.lower()
    assert "replaces only the matching guidance omnigent supplied earlier" in notice
    for term in ("mandate", "charter", "persona"):
        assert term not in notice


@pytest.mark.parametrize("text", [None, ""], ids=["missing", "empty"])
def test_removal_delivery_stays_retryable_until_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None
) -> None:
    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    for state in ("_latest", "_latest_update", "_given", "_pending"):
        monkeypatch.setattr(instructions, state, {})
    session_id = "conv_removal"
    bridge_dir = bridge.prepare_bridge_dir(session_id, workspace=tmp_path)
    instructions.remember_given_instructions(session_id, "Earlier guidance.")
    instructions.remember_session_instructions(session_id, "")
    for _ in range(2):
        assert (
            instructions.session_instructions_update(session_id)
            == PROJECT_INSTRUCTIONS_REMOVED_NOTICE
        )
        instructions.mark_delivery_unresolved(session_id)
        deliver_claude_instructions_update(bridge_dir, text)
        instructions.remember_pending_instructions(session_id, None)
        pending_file = bridge_dir / bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE
        assert pending_file.read_text() == PROJECT_INSTRUCTIONS_REMOVED_NOTICE
        assert (
            bridge_dir / bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE
        ).read_text() == PROJECT_INSTRUCTIONS_REMOVED_NOTICE
        # A cancelled turn can consume the notice without accepting the removal.
        pending_file.unlink()
        assert instructions._given[session_id] == "Earlier guidance."
        assert instructions._pending[session_id] is None
    instructions.remember_given_instructions(session_id, None)
    assert instructions._given[session_id] is None
    assert session_id not in instructions._pending
    assert instructions.session_instructions_update(session_id) is None


@pytest.mark.parametrize(
    "mode",
    [
        "edit",
        "checkpoint-edit",
        "undelivered",
        "restart",
        "clear",
        "retired-before-claim",
        "registry-relaunch",
        "registry-relaunch-transfer",
        "registry-relaunch-other-role",
        "relaunch",
        "revert",
        "revert-after-consumed",
        "revert-failed-repair",
        "cancel-failed-repair",
        "replace",
        "cancel-delivery",
        "write-failure",
        "startup-write-failure",
    ],
)
async def test_hidden_update_lifecycle(
    app: Any, db_uri: str, tmp_path: Any, monkeypatch: Any, capsys: Any, mode: str
) -> None:
    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    monkeypatch.setattr("omnigent.harnesses.devin_native.bridge._BRIDGE_ROOT", tmp_path / "devin")
    for state in ("_latest", "_latest_update", "_given", "_pending"):
        monkeypatch.setattr(instructions, state, {})
    monkeypatch.setattr(instructions, "_retired", set())
    old_text = "Old mandate. 日本語"
    new_text = "New mandate. 日本語 <guidance>✓</guidance>" * 300
    expected_text = new_text
    old_update_text = old_text
    if mode == "checkpoint-edit":
        old_text += "\n\nEarlier checkpoint."
        new_text += "\n\nLatest checkpoint."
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
                return output and json.loads(output)["hookSpecificOutput"]["additionalContext"]

            async def refresh(text: str) -> None:
                response = await client.post(
                    f"/v1/sessions/{session_id}/instructions",
                    json={
                        "session_instructions": text,
                        **(
                            {"session_update_instructions": expected_text}
                            if mode == "checkpoint-edit"
                            else {}
                        ),
                    },
                )
                assert response.status_code == 200

            person_content = [{"type": "input_text", "text": "Continue."}]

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
                        "content": person_content,
                    },
                )
                assert result.status_code == 200 and f"response.{outcome}" in result.text
                assert terminal.posted_bodies[-1]["content"] == person_content

            instructions.remember_session_instructions(session_id, old_text, old_update_text)
            instructions.remember_given_instructions(session_id, old_update_text)
            if mode.startswith("registry-relaunch"):
                instructions.transfer_session_instructions(session_id, "conv_replacement")
                instance = make_test_terminal_instance("claude", "main", tmp_path)
                launch = AsyncMock(return_value=instance)
                monkeypatch.setattr(instance, "start_idle_watcher_thread", lambda **_kwargs: None)
                launch_terminal = partial(
                    registry.launch_required_terminal,
                    session_id=session_id,
                    terminal_name="claude",
                    session_key="main",
                    spec=TerminalEnvSpec(command="claude"),
                    resource_role=(
                        None
                        if mode == "registry-relaunch-other-role"
                        else CLAUDE_NATIVE_TERMINAL_ROLE
                    ),
                )
                with monkeypatch.context() as failed_launch:
                    failed_launch.setattr(registry.terminal_registry, "launch", launch)
                    for error in (RuntimeError("Launch failed."), asyncio.CancelledError()):
                        launch.side_effect = error
                        with pytest.raises(type(error)):
                            await launch_terminal()
                        assert instructions.claim_instructions_publication(session_id) == 0
                registry.terminal_registry._by_conversation[session_id] = {
                    ("claude", "main"): instance
                }
                if mode == "registry-relaunch-transfer":
                    registry.set_session_background_publisher(lambda *_args: None)
                    registry._terminal_roles[(session_id, "terminal_claude_main")] = (
                        CLAUDE_NATIVE_TERMINAL_ROLE
                    )
                    is_alive = instance.is_alive

                    async def transfer_during_liveness() -> bool:
                        monkeypatch.setattr(instance, "is_alive", is_alive)
                        moved = await registry.transfer_terminal(
                            session_id, "conv_replacement", "terminal_claude_main"
                        )
                        assert moved is not None
                        return True

                    monkeypatch.setattr(instance, "is_alive", transfer_during_liveness)
                await launch_terminal()
                if mode != "registry-relaunch":
                    assert instructions.claim_instructions_publication(session_id) == 0
                    return
            if mode == "retired-before-claim":
                from omnigent.runtime.host_restart import HostRestartNotices

                source = session_id
                suspended, release = asyncio.Event(), asyncio.Event()
                apply = HostRestartNotices.apply

                async def hold_before_claim(
                    notices: Any, conversation_id: str, *args: Any, **kwargs: Any
                ) -> Any:
                    if conversation_id == source:
                        suspended.set()
                        await release.wait()
                    return await apply(notices, conversation_id, *args, **kwargs)

                monkeypatch.setattr(HostRestartNotices, "apply", hold_before_claim)
                await refresh(new_text)
                source_turn = asyncio.create_task(turn())
                await asyncio.wait_for(suspended.wait(), timeout=10)
            if mode in {"clear", "retired-before-claim"}:
                registry.terminal_registry._by_conversation[session_id] = {
                    ("claude", "main"): make_test_terminal_instance("claude", "main", tmp_path)
                }
                registry._terminal_roles[(session_id, "terminal_claude_main")] = "claude-native"
                target = store.create_conversation(
                    agent_id="a" * 32, labels={bridge.BRIDGE_ID_LABEL_KEY: bridge_id}
                ).id
                if mode == "retired-before-claim":
                    instructions.remember_given_instructions(target, old_text)
                    instructions.transfer_session_instructions(target, source)
                moved = await client.post(
                    f"/v1/sessions/{session_id}/resources/terminals/terminal_claude_main/transfer",
                    json={"target_session_id": target},
                )
                assert moved.status_code == 200
                session_id = target
                bridge.write_active_session_id(bridge_dir, target)
                if mode == "retired-before-claim":
                    try:
                        await refresh("Newest mandate.")
                        await turn()
                        assert instructions._given[target] == "Newest mandate."
                    finally:
                        release.set()
                        await source_turn
                    for name in (
                        bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE,
                        bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
                    ):
                        assert (bridge_dir / name).read_text().endswith("Newest mandate.")
                    assert instructions._given[source] == old_text
                    assert source not in instructions._pending
                    deleted = await client.delete(f"/v1/sessions/{source}")
                    assert deleted.status_code == 200
                    assert instructions.claim_instructions_publication(source) > 0
                    return
                await turn()
                assert context("instructions-update") == context("startup-context") == ""
            await refresh(new_text)
            if mode in {"cancel-delivery", "write-failure", "startup-write-failure"}:
                written, cancel_sent, release_write = (threading.Event() for _ in range(3))
                loop = asyncio.get_running_loop()
                replace = os.replace

                def intercept_write(source: Any, target: Any) -> None:
                    if (
                        mode == "startup-write-failure"
                        and Path(target).name == bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE
                    ):
                        # Only the persistent copy fails; delivery must stay pending.
                        raise OSError("Startup copy write failed.")
                    if Path(target).name == bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE:
                        if mode == "write-failure":
                            raise OSError("Context write failed.")
                        if mode == "cancel-delivery":
                            loop.call_soon_threadsafe(task.cancel)
                            cancel_sent.set()
                            release_write.wait(timeout=10)
                    replace(source, target)
                    if Path(target).name == bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE:
                        written.set()

                with monkeypatch.context() as fault:
                    fault.setattr(os, "replace", intercept_write)
                    task = asyncio.create_task(turn())
                    if mode == "cancel-delivery":
                        # The cancelled turn keeps its slot while its writer is still running.
                        try:
                            await poll_until_async(cancel_sent.is_set, timeout_s=10)
                        except AssertionError:
                            # Shows whether a turn await or another thread held the write back.
                            raise AssertionError(_where_work_waits()) from None
                        for _ in range(20):
                            await asyncio.sleep(0)
                        assert not task.done()
                        release_write.set()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    assert task.cancelled() == (mode == "cancel-delivery")
                    if mode == "cancel-delivery":
                        await poll_until_async(written.is_set, timeout_s=10)
                        assert not terminal.posted_bodies
                assert session_id not in runner.state.active_turns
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
                await refresh("Newest mandate.")
            if mode in {
                "revert",
                "revert-after-consumed",
                "revert-failed-repair",
                "cancel-failed-repair",
                "cancel-delivery",
            }:
                if mode in {
                    "revert-after-consumed",
                    "revert-failed-repair",
                    "cancel-failed-repair",
                }:
                    stream = terminal.stream
                    current_update = compose_project_instructions_update(new_text)

                    def consume_before_cancel(*args: Any, **kwargs: Any) -> Any:
                        assert context("instructions-update") == current_update
                        return stream(*args, **kwargs)

                    with monkeypatch.context() as cancelled_turn:
                        cancelled_turn.setattr(terminal, "stream", consume_before_cancel)
                        await turn(cancelled=True)
                elif mode == "revert":
                    await turn(failed=True)
                assert instructions._given[session_id] == old_text
                await refresh(old_text)
                if mode in {"revert-failed-repair", "cancel-failed-repair"}:
                    # The repair's write fails once; the next turn must still restore the text.
                    replace = os.replace
                    loop = asyncio.get_running_loop()

                    def fail_repair(source: Any, target: Any) -> None:
                        if Path(target).name == bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE:
                            if mode == "cancel-failed-repair":
                                loop.call_soon_threadsafe(task.cancel)
                            raise OSError("Repair write failed.")
                        replace(source, target)

                    with monkeypatch.context() as failing:
                        failing.setattr(os, "replace", fail_repair)
                        if mode == "cancel-failed-repair":
                            task = asyncio.create_task(turn())
                            with contextlib.suppress(asyncio.CancelledError):
                                await task
                        else:
                            await turn()
                await turn()
                notice = context("instructions-update")
                assert notice == compose_project_instructions_update(old_text)
                assert session_id not in instructions._pending
                assert context("instructions-update") == ""
                startup = context("startup-context")
                assert startup == PROJECT_INSTRUCTIONS_SESSION_START_NOTICE + old_text
                return
            if mode == "undelivered":
                await turn(failed=True)
                assert instructions.session_instructions_update(session_id) is not None
            await turn()
            expected = "Newest mandate." if mode in {"restart", "relaunch"} else expected_text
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
                notice = context("instructions-update")
                assert notice == compose_project_instructions_update(expected)
                if mode == "edit":
                    preview = PROJECT_INSTRUCTIONS_SESSION_START_NOTICE.rsplit(". ", 1)[-1].strip()
                    assert preview in notice
            assert context("instructions-update") == ""
            assert expected in context("startup-context")
            if mode == "checkpoint-edit":
                assert instructions._given[session_id] == expected
                assert instructions.latest_session_instructions(session_id) == new_text
                spec = AgentSpec(
                    spec_version=1,
                    name="claude_code",
                    instructions="Be concise.",
                    executor=ExecutorSpec(),
                )
                assert new_text in await _native_startup_instructions(spec, None, session_id)
            assert instructions.session_instructions_update(session_id) is None
            await turn()
            assert context("instructions-update") == ""
            deleted = await client.delete(f"/v1/sessions/{session_id}")
            assert deleted.status_code == 200
            assert session_id not in instructions._given
            assert instructions.latest_session_instructions(session_id) is None


def test_a_stale_write_to_a_shared_bridge_never_lands_last(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # After a /clear, the old session's delayed write of B finishes after the new one wrote C.
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    shared = bridge.bridge_dir_for_bridge_id("conv_shared")
    shared.mkdir(parents=True)
    older, newer = (
        instructions.claim_instructions_publication(),
        instructions.claim_instructions_publication(),
    )
    instructions.deliver_in_claim_order(shared, "C", publication=newer)
    instructions.deliver_in_claim_order(shared, "B", publication=older)
    for name in (
        bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE,
        bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
    ):
        assert (shared / name).read_text().endswith("C")

    # A newer write whose prompt file lands but whose startup write fails must still fence
    # an older write that resumes afterwards, and the failed newer write stays retryable.
    delayed, failing = (
        instructions.claim_instructions_publication(),
        instructions.claim_instructions_publication(),
    )
    startup_fails = True
    real_startup_write = bridge.write_startup_instructions_update

    def write_startup_unless_failing(bridge_dir: Path, text: str) -> None:
        if startup_fails and text.endswith("D"):
            raise OSError("startup write failed")
        real_startup_write(bridge_dir, text)

    monkeypatch.setattr(bridge, "write_startup_instructions_update", write_startup_unless_failing)
    with pytest.raises(OSError):
        instructions.deliver_in_claim_order(shared, "D", publication=failing)
    instructions.deliver_in_claim_order(shared, "E", publication=delayed)
    assert (shared / bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE).read_text().endswith("D")
    assert not (shared / bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE).read_text().endswith("E")
    startup_fails = False
    instructions.deliver_in_claim_order(shared, "D", publication=failing)
    assert (shared / bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE).read_text().endswith("D")


def test_a_relaunch_barrier_skips_an_older_write_but_not_a_newer_one(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # A stalled write claimed before a relaunch must not land after the relaunch's reset.
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    shared = bridge.bridge_dir_for_bridge_id("conv_relaunch")
    shared.mkdir(parents=True)
    older = instructions.claim_instructions_publication()
    relaunch = instructions.claim_instructions_publication()
    instructions.advance_publication_barrier(shared, publication=relaunch)
    instructions.deliver_in_claim_order(shared, "B", publication=older)
    assert not (shared / bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE).exists()
    newest = instructions.claim_instructions_publication()
    instructions.deliver_in_claim_order(shared, "D", publication=newest)
    assert (shared / bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE).read_text().endswith("D")
