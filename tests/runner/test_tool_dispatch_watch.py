"""Tests for runner-local session watcher tools (``sys_watch_set``, ``sys_watch_cancel``)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.policies.builtins.safety import ask_on_scheduled_task_change
from omnigent.runner import app as runner_app
from omnigent.runner import watch as runner_watch
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.tools.builtins.watch import validate_watch_set_args


class _WatchPostRecorder:
    """``httpx.MockTransport`` handler that records watcher wake POSTs."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.post_seen = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(
            {
                "url": request.url.path,
                "method": request.method,
                "json": json.loads(request.content),
            }
        )
        self.post_seen.set()
        return httpx.Response(202, json={"queued": True})


def test_validate_watch_set_args_bounds() -> None:
    """Rejects malformed commands, modes, intervals, TTLs, and booleans."""
    assert isinstance(validate_watch_set_args({}), str)
    assert isinstance(validate_watch_set_args({"command": "   "}), str)
    assert isinstance(validate_watch_set_args({"command": "echo hi", "mode": "bogus"}), str)
    assert isinstance(validate_watch_set_args({"command": "echo hi", "interval_seconds": 1}), str)
    assert isinstance(
        validate_watch_set_args({"command": "echo hi", "interval_seconds": True}), str
    )
    assert isinstance(validate_watch_set_args({"command": "echo hi", "ttl_seconds": 1}), str)
    assert isinstance(
        validate_watch_set_args({"command": "echo hi", "mode": "on_exit_zero", "repeat": True}),
        str,
    )
    cfg = validate_watch_set_args({"command": "echo ok", "interval_seconds": 30, "note": "ci"})
    assert not isinstance(cfg, str)
    assert cfg.command == "echo ok"
    assert cfg.mode == "on_change"
    assert cfg.interval_seconds == 30.0
    assert cfg.note == "ci"


def test_policy_reviews_watch_command_once_at_registration() -> None:
    """Safety policy denies invalid watch args and asks with the quoted command for valid ones."""
    bad = ask_on_scheduled_task_change(
        {"type": "tool_call", "target": "sys_watch_set", "data": {"arguments": {}}}
    )
    assert bad["result"] == "DENY"

    good = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_watch_set",
            "data": {
                "arguments": {
                    "command": "gh pr view 42 --json state",
                    "mode": "on_change",
                    "interval_seconds": 60,
                    "note": "watch PR #42",
                }
            },
        }
    )
    assert good["result"] == "ASK"
    assert "> gh pr view 42 --json state" in good["reason"]
    assert "mode=on_change" in good["reason"]


@pytest.mark.asyncio
async def test_watch_on_change_stays_silent_then_wakes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No wake POST is sent while output is unchanged; wakes once when output changes."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    state_file = tmp_path / "state.txt"
    state_file.write_text("pending\n", encoding="utf-8")
    cmd = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'print(Path({str(state_file)!r}).read_text().strip())"'
    )

    recorder = _WatchPostRecorder()
    transport = httpx.MockTransport(recorder)

    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": cmd,
                    "mode": "on_change",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                    "note": "wait for state",
                }
            ),
            conversation_id="conv_watch_change",
            server_client=client,
        )
        res = json.loads(raw)
        assert res["status"] == "watching"
        assert res["watch_id"].startswith("watch_")

        # Let a couple of unchanged checks run: zero wake POSTs should fire.
        await asyncio.sleep(0.18)
        assert len(recorder.posts) == 0

        # Mutate the watched state; watcher should wake once and auto-cancel.
        state_file.write_text("merged\n", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
        await asyncio.sleep(0.12)

    assert len(recorder.posts) == 1
    post = recorder.posts[0]
    assert post["url"] == "/v1/sessions/conv_watch_change/events"
    text = post["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {res['watch_id']} triggered]" in text
    assert "note: 'wait for state'" in text
    assert "merged" in text
    assert post["json"]["data"]["is_meta"] is True


@pytest.mark.asyncio
async def test_watch_on_exit_zero_wakes_only_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``on_exit_zero`` ignores non-zero exits and wakes once when exit code becomes 0."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    flag_file = tmp_path / "ready"
    cmd = (
        f'{sys.executable} -c "import sys; from pathlib import Path; '
        f"p = Path({str(flag_file)!r}); "
        f"print('ready!') if p.exists() else sys.exit(1)\""
    )

    recorder = _WatchPostRecorder()
    transport = httpx.MockTransport(recorder)

    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": cmd,
                    "mode": "on_exit_zero",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                }
            ),
            conversation_id="conv_watch_rc",
            server_client=client,
        )
        res = json.loads(raw)
        assert res["status"] == "watching"

        await asyncio.sleep(0.15)
        assert len(recorder.posts) == 0

        flag_file.write_text("ok", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)

    assert len(recorder.posts) == 1
    text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {res['watch_id']} triggered]" in text
    assert "exit_code=0" in text
    assert "ready!" in text


@pytest.mark.asyncio
async def test_watch_cancel_and_session_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sys_watch_cancel`` cancels an active watcher, and the per-session cap is enforced."""
    monkeypatch.setattr(runner_watch, "MAX_WATCHERS_PER_SESSION", 1)
    recorder = _WatchPostRecorder()
    transport = httpx.MockTransport(recorder)

    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        raw1 = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'print(1)'",
                    "baseline": "1",
                    "interval_seconds": 60,
                    "ttl_seconds": 600,
                }
            ),
            conversation_id="conv_watch_cap",
            server_client=client,
        )
        res1 = json.loads(raw1)
        assert res1["status"] == "watching"

        raw2 = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'print(2)'",
                    "baseline": "2",
                    "interval_seconds": 60,
                    "ttl_seconds": 600,
                }
            ),
            conversation_id="conv_watch_cap",
            server_client=client,
        )
        res2 = json.loads(raw2)
        assert "error" in res2
        assert "active watchers" in res2["error"]

        cancel_raw = await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": res1["watch_id"]}),
            conversation_id="conv_watch_cap",
            server_client=client,
        )
        assert json.loads(cancel_raw)["status"] == "cancelled"

        # Cancelling again returns not_found.
        cancel_again = await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": res1["watch_id"]}),
            conversation_id="conv_watch_cap",
            server_client=client,
        )
        assert json.loads(cancel_again)["status"] == "not_found"

    # Cleanup verification.
    assert not runner_app._session_timers.get("conv_watch_cap")


@pytest.mark.asyncio
async def test_watch_on_change_repeat_updates_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``repeat=True``, each change updates the baseline and keeps watching."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    state_file = tmp_path / "repeat.txt"
    state_file.write_text("v1\n", encoding="utf-8")
    cmd = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'print(Path({str(state_file)!r}).read_text().strip())"'
    )

    recorder = _WatchPostRecorder()
    transport = httpx.MockTransport(recorder)

    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": cmd,
                    "mode": "on_change",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                    "repeat": True,
                }
            ),
            conversation_id="conv_watch_repeat",
            server_client=client,
        )
        res = json.loads(raw)
        assert res["status"] == "watching"

        state_file.write_text("v2\n", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
        assert "v2" in recorder.posts[0]["json"]["data"]["content"][0]["text"]

        recorder.post_seen.clear()
        await asyncio.sleep(0.15)  # custom-lint: disable=sleep-then-assert -- verify no dupe wake
        assert len(recorder.posts) == 1

        state_file.write_text("v3\n", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
        assert len(recorder.posts) == 2
        assert "v3" in recorder.posts[1]["json"]["data"]["content"][0]["text"]

        await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": res["watch_id"]}),
            conversation_id="conv_watch_repeat",
            server_client=client,
        )


@pytest.mark.asyncio
async def test_watch_ttl_expiry_notifies_or_stops_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TTL expiry wakes once with ``expired`` when notify_on_timeout=True, else stops silently."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_TTL_SECONDS", 0.12)

    rec_notify = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rec_notify), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'print(1)'",
                    "baseline": "1",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 0.12,
                    "notify_on_timeout": True,
                }
            ),
            conversation_id="conv_watch_ttl_notify",
            server_client=client,
        )
        wid = json.loads(raw)["watch_id"]
        await asyncio.wait_for(rec_notify.post_seen.wait(), timeout=2.0)
    assert len(rec_notify.posts) == 1
    assert (
        f"[System: watch {wid} expired]"
        in rec_notify.posts[0]["json"]["data"]["content"][0]["text"]
    )

    rec_silent = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rec_silent), base_url="http://server"
    ) as client:
        await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'print(1)'",
                    "baseline": "1",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 0.12,
                    "notify_on_timeout": False,
                }
            ),
            conversation_id="conv_watch_ttl_silent",
            server_client=client,
        )
        await asyncio.sleep(0.25)
    assert len(rec_silent.posts) == 0


@pytest.mark.asyncio
async def test_watch_consecutive_errors_and_initial_baseline_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing baseline rejects registration; repeated check errors wake once with ``failed``."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)

    recorder = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
        bad_raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'import sys; sys.exit(2)'",
                    "mode": "on_change",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                }
            ),
            conversation_id="conv_watch_err",
            server_client=client,
        )
        assert "initial baseline check exited with status 2" in json.loads(bad_raw)["error"]

        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c 'import sys; sys.exit(2)'",
                    "mode": "on_change",
                    "baseline": "ok",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                    "max_consecutive_errors": 2,
                }
            ),
            conversation_id="conv_watch_err",
            server_client=client,
        )
        wid = json.loads(raw)["watch_id"]
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)

    assert len(recorder.posts) == 1
    text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {wid} failed]" in text
    assert "2 consecutive errors" in text
