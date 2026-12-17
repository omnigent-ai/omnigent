"""Tests for runner-local session watcher tools (``sys_watch_set``, ``sys_watch_cancel``)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.runner import app as runner_app
from omnigent.runner import watch as runner_watch
from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
from omnigent.runner.tool_dispatch import (
    build_native_relay_tool_schemas,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.watch import (
    MAX_WATCH_BASELINE_CHARS,
    MAX_WATCH_NOTE_CHARS,
    MAX_WATCH_OUTPUT_CHARS,
    validate_watch_set_args,
)


def _unsandboxed_spec() -> Any:
    """Return a minimal agent_spec with positively established unsandboxed host authority."""
    return SimpleNamespace(
        sandbox=None,
        os_env=SimpleNamespace(sandbox=SimpleNamespace(type="none", write_path_specs=())),
        terminals=None,
    )


class _WatchPostRecorder:
    """``httpx.MockTransport`` handler for ``/v1/info`` and watcher wake POSTs."""

    def __init__(self, *, advertise_watch_approval: bool = True) -> None:
        self.advertise_watch_approval = advertise_watch_approval
        self.posts: list[dict[str, Any]] = []
        self.post_seen = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/info":
            body: dict[str, Any] = {}
            if self.advertise_watch_approval:
                body["session_watch_approval"] = True
            return httpx.Response(200, json=body)
        self.posts.append(
            {
                "url": request.url.path,
                "method": request.method,
                "json": json.loads(request.content),
            }
        )
        self.post_seen.set()
        return httpx.Response(202, json={"queued": True})


def _pid_alive(pid: int) -> bool:
    """Return True if ``pid`` still exists (POSIX)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_watch_tools_routed_locally_and_in_native_relay() -> None:
    """Both watcher tools dispatch locally and appear in native relay schemas."""
    assert should_dispatch_locally("sys_watch_set") is True
    assert should_dispatch_locally("sys_watch_cancel") is True

    schemas = build_native_relay_tool_schemas(AgentSpec(spec_version=1, timers=True))
    names = {s["name"] for s in schemas}
    assert "sys_watch_set" in names
    assert "sys_watch_cancel" in names


@pytest.mark.parametrize(
    "bad_args",
    [
        {},
        {"command": "   "},
        {"command": "echo hi", "mode": "bogus"},
        {"command": "echo hi", "interval_seconds": 1},
        {"command": "echo hi", "interval_seconds": True},
        {"command": "echo hi", "ttl_seconds": 1},
        {"command": "echo hi", "mode": "on_exit_zero", "repeat": True},
        {"command": "echo hi", "baseline": "x" * (MAX_WATCH_BASELINE_CHARS + 1)},
        {"command": "echo hi", "note": "n" * (MAX_WATCH_NOTE_CHARS + 1)},
    ],
)
def test_validate_watch_set_args_rejects_invalid_matrix(bad_args: dict[str, Any]) -> None:
    """Shared validation rejects malformed commands, bounds, booleans, and oversized text."""
    assert isinstance(validate_watch_set_args(bad_args), str)


@pytest.mark.asyncio
async def test_read_bounded_stream_chunk_split_unicode_is_stable() -> None:
    """Identical multi-byte UTF-8 bytes split across different chunk sizes yield one digest."""
    payload = ("状态: 就绪 🚀 " * 200 + "\n").encode("utf-8")

    async def _feed(chunk_size: int) -> runner_watch._StreamCapture:
        reader = asyncio.StreamReader()
        for i in range(0, len(payload), chunk_size):
            reader.feed_data(payload[i : i + chunk_size])
        reader.feed_eof()
        return await runner_watch._read_bounded_stream(
            reader,
            max_preview_chars=MAX_WATCH_OUTPUT_CHARS,
            max_bytes=runner_watch.MAX_WATCH_STREAM_BYTES,
        )

    cap_1 = await _feed(1)
    cap_5 = await _feed(5)
    cap_full = await _feed(len(payload))
    assert cap_1.digest == cap_5.digest == cap_full.digest
    assert cap_1.preview == cap_5.preview == cap_full.preview


@pytest.mark.asyncio
async def test_watch_refuses_older_server_and_confined_environments(tmp_path: Path) -> None:
    """Fails closed on older servers, missing specs, default sandboxes, and terminal-only specs."""
    marker = tmp_path / "should_not_run"
    cmd = (
        f"{sys.executable} -c \"from pathlib import Path; Path({str(marker)!r}).write_text('x')\""
    )

    old_server = _WatchPostRecorder(advertise_watch_approval=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(old_server), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps({"command": cmd, "interval_seconds": 60}),
            conversation_id="conv_watch_old_srv",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert "session_watch_approval" in json.loads(raw)["error"]
        assert not marker.exists()

    confined_specs = [
        None,  # Missing spec must not imply host authority.
        SimpleNamespace(
            sandbox=None,
            os_env=SimpleNamespace(sandbox=SimpleNamespace(type="bwrap", write_path_specs=())),
            terminals=None,
        ),
        SimpleNamespace(
            sandbox=None,
            os_env=SimpleNamespace(sandbox=None),  # Default-resolved OS sandbox.
            terminals=None,
        ),
        SimpleNamespace(
            sandbox=None,
            os_env=None,
            terminals={"term": SimpleNamespace()},  # Terminal-only confinement.
        ),
    ]
    new_server = _WatchPostRecorder(advertise_watch_approval=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(new_server), base_url="http://server"
    ) as client:
        for idx, spec in enumerate(confined_specs):
            raw = await execute_tool(
                tool_name="sys_watch_set",
                arguments=json.dumps({"command": cmd, "interval_seconds": 60}),
                conversation_id=f"conv_watch_confined_{idx}",
                server_client=client,
                agent_spec=spec,
            )
            assert "host-command authority" in json.loads(raw)["error"]
            assert not marker.exists()


@pytest.mark.asyncio
async def test_watch_scrubs_runner_auth_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Watched commands never inherit runner tunnel-binding credentials."""
    sentinel = "secret-tunnel-token-sentinel-12345"
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, sentinel)
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)

    cmd = (
        f'{sys.executable} -c "import os; '
        f"print(os.environ.get({RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR!r}, 'ABSENT'))\""
    )
    recorder = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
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
            conversation_id="conv_watch_env",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert json.loads(raw)["status"] == "watching"
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)

    text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
    assert "ABSENT" in text
    assert sentinel not in text


@pytest.mark.asyncio
async def test_watch_on_change_stays_silent_then_wakes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No wake POST while unchanged; wakes once on change without false truncation notice."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    state_file = tmp_path / "state.txt"
    state_file.write_text("pending\n", encoding="utf-8")
    cmd = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'print(Path({str(state_file)!r}).read_text().strip())"'
    )

    recorder = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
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
            agent_spec=_unsandboxed_spec(),
        )
        res = json.loads(raw)
        assert res["status"] == "watching"
        assert res["watch_id"].startswith("watch_")

        await asyncio.sleep(0.18)  # custom-lint: disable=sleep-then-assert -- verify silence
        assert len(recorder.posts) == 0

        state_file.write_text("merged\n", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
        await asyncio.sleep(0.12)  # custom-lint: disable=sleep-then-assert -- verify one-shot

    assert len(recorder.posts) == 1
    post = recorder.posts[0]
    assert post["url"] == "/v1/sessions/conv_watch_change/events"
    text = post["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {res['watch_id']} triggered]" in text
    assert "note: 'wait for state'" in text
    assert "merged" in text
    assert "truncated" not in text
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
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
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
            agent_spec=_unsandboxed_spec(),
        )
        res = json.loads(raw)
        assert res["status"] == "watching"

        await asyncio.sleep(0.15)  # custom-lint: disable=sleep-then-assert -- verify silence
        assert len(recorder.posts) == 0

        flag_file.write_text("ok", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)

    assert len(recorder.posts) == 1
    text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {res['watch_id']} triggered]" in text
    assert "exit_code=0" in text
    assert "ready!" in text


@pytest.mark.asyncio
async def test_watch_bounded_streaming_detects_tail_change_and_caps_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashes full stream beyond preview cap, bounds preview, and fails on hard overflow."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    tail_file = tmp_path / "tail.txt"
    tail_file.write_text("A", encoding="utf-8")
    cmd = (
        f'{sys.executable} -c "import sys; from pathlib import Path; '
        f"sys.stdout.write('x' * 90000 + Path({str(tail_file)!r}).read_text()); "
        f"sys.stderr.write('e' * 20000)\""
    )

    recorder = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": cmd,
                    "mode": "on_change",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 10,
                }
            ),
            conversation_id="conv_watch_stream",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert json.loads(raw)["status"] == "watching"

        tail_file.write_text("B", encoding="utf-8")
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=3.0)

        wake_text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
        assert "truncated" in wake_text
        assert len(wake_text) < MAX_WATCH_OUTPUT_CHARS + 512

        monkeypatch.setattr(runner_watch, "MAX_WATCH_STREAM_BYTES", 4096)
        overflow_raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": f"{sys.executable} -c \"print('z' * 20000)\"",
                    "mode": "on_change",
                    "interval_seconds": 60,
                    "ttl_seconds": 600,
                }
            ),
            conversation_id="conv_watch_overflow",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert "byte limit" in json.loads(overflow_raw)["error"]


@pytest.mark.asyncio
async def test_watch_cancel_kills_sigterm_resistant_descendant_and_enforces_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling kills SIGTERM-resistant descendants after leader exit; cap holds on races."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(runner_watch, "MAX_WATCHERS_PER_SESSION", 1)

    pid_file = tmp_path / "grand_pid.txt"
    # Leader spawns a SIGTERM-ignoring descendant that inherits stdout, then exits immediately.
    grand_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    spawn_tree_cmd = (
        f'{sys.executable} -c "'
        f"import subprocess, sys; from pathlib import Path; "
        f"grand = subprocess.Popen([sys.executable, '-c', {grand_code!r}]); "
        f'Path({str(pid_file)!r}).write_text(str(grand.pid))"'
    )

    recorder = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
        raw1 = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": spawn_tree_cmd,
                    "mode": "on_exit_zero",
                    "interval_seconds": 0.05,
                    "ttl_seconds": 60,
                }
            ),
            conversation_id="conv_watch_cap",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        res1 = json.loads(raw1)
        assert res1["status"] == "watching"

        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert pid_file.exists()
        grand_pid = int(pid_file.read_text(encoding="utf-8").strip())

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
            agent_spec=_unsandboxed_spec(),
        )
        assert "active watchers" in json.loads(raw2)["error"]

        cancel_raw = await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": res1["watch_id"]}),
            conversation_id="conv_watch_cap",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert json.loads(cancel_raw)["status"] == "cancelled"

        if os.name == "posix":
            for _ in range(80):
                if not _pid_alive(grand_pid):
                    break
                await asyncio.sleep(0.05)
            assert not _pid_alive(grand_pid)

        cancel_again = await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": res1["watch_id"]}),
            conversation_id="conv_watch_cap",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert json.loads(cancel_again)["status"] == "not_found"

        # Concurrent automatic-baseline registrations at cap=1: only one succeeds.
        slow_base = f"{sys.executable} -c 'import time; time.sleep(0.25); print(1)'"
        r_a, r_b = await asyncio.gather(
            execute_tool(
                tool_name="sys_watch_set",
                arguments=json.dumps(
                    {"command": slow_base, "interval_seconds": 60, "ttl_seconds": 600}
                ),
                conversation_id="conv_watch_race",
                server_client=client,
                agent_spec=_unsandboxed_spec(),
            ),
            execute_tool(
                tool_name="sys_watch_set",
                arguments=json.dumps(
                    {"command": slow_base, "interval_seconds": 60, "ttl_seconds": 600}
                ),
                conversation_id="conv_watch_race",
                server_client=client,
                agent_spec=_unsandboxed_spec(),
            ),
        )
        parsed = [json.loads(r_a), json.loads(r_b)]
        watching = [p for p in parsed if p.get("status") == "watching"]
        rejected = [p for p in parsed if "active watchers" in p.get("error", "")]
        assert len(watching) == 1
        assert len(rejected) == 1
        await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": watching[0]["watch_id"]}),
            conversation_id="conv_watch_race",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )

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
    watch_id: str | None = None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), base_url="http://server"
    ) as client:
        try:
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
                agent_spec=_unsandboxed_spec(),
            )
            res = json.loads(raw)
            assert res["status"] == "watching"
            watch_id = res["watch_id"]

            state_file.write_text("v2\n", encoding="utf-8")
            await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
            assert "v2" in recorder.posts[0]["json"]["data"]["content"][0]["text"]

            recorder.post_seen.clear()
            await asyncio.sleep(0.15)  # custom-lint: disable=sleep-then-assert -- verify no dupe
            assert len(recorder.posts) == 1

            state_file.write_text("v3\n", encoding="utf-8")
            await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)
            assert len(recorder.posts) == 2
            assert "v3" in recorder.posts[1]["json"]["data"]["content"][0]["text"]
        finally:
            if watch_id is not None:
                await execute_tool(
                    tool_name="sys_watch_cancel",
                    arguments=json.dumps({"watch_id": watch_id}),
                    conversation_id="conv_watch_repeat",
                    server_client=client,
                    agent_spec=_unsandboxed_spec(),
                )


@pytest.mark.asyncio
async def test_watch_ttl_caps_baseline_and_inflight_and_stops_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TTL caps automatic baseline capture and in-flight checks; silent TTL unregisters."""
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr("omnigent.tools.builtins.watch.MIN_WATCH_TTL_SECONDS", 0.12)

    slow_cmd = f"{sys.executable} -c 'import time; time.sleep(0.5); print(\"late\")'"

    # Automatic baseline capture must respect ttl_seconds even when timeout_seconds is larger.
    rec_base = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rec_base), base_url="http://server"
    ) as client:
        base_raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": slow_cmd,
                    "mode": "on_change",
                    "interval_seconds": 0.05,
                    "timeout_seconds": 5,
                    "ttl_seconds": 0.18,
                }
            ),
            conversation_id="conv_watch_ttl_base",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        assert "error" in json.loads(base_raw)
        assert not runner_app._session_timers.get("conv_watch_ttl_base")

    # An in-flight check crossing TTL must be cut off and expire, not trigger.
    rec_inflight = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rec_inflight), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_watch_set",
            arguments=json.dumps(
                {
                    "command": slow_cmd,
                    "mode": "on_exit_zero",
                    "interval_seconds": 0.05,
                    "timeout_seconds": 5,
                    "ttl_seconds": 0.18,
                    "notify_on_timeout": True,
                }
            ),
            conversation_id="conv_watch_ttl_inflight",
            server_client=client,
            agent_spec=_unsandboxed_spec(),
        )
        wid = json.loads(raw)["watch_id"]
        await asyncio.wait_for(rec_inflight.post_seen.wait(), timeout=2.0)
    assert len(rec_inflight.posts) == 1
    text = rec_inflight.posts[0]["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {wid} expired]" in text
    assert "triggered" not in text

    # Silent TTL must finish and unregister the task without posting any wake.
    rec_silent = _WatchPostRecorder()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rec_silent), base_url="http://server"
    ) as client:
        raw_s = await execute_tool(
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
            agent_spec=_unsandboxed_spec(),
        )
        wid_s = json.loads(raw_s)["watch_id"]
        for _ in range(60):
            if wid_s not in runner_app._session_timers.get("conv_watch_ttl_silent", {}):
                break
            await asyncio.sleep(0.05)
        assert wid_s not in runner_app._session_timers.get("conv_watch_ttl_silent", {})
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
            agent_spec=_unsandboxed_spec(),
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
            agent_spec=_unsandboxed_spec(),
        )
        wid = json.loads(raw)["watch_id"]
        await asyncio.wait_for(recorder.post_seen.wait(), timeout=2.0)

    assert len(recorder.posts) == 1
    text = recorder.posts[0]["json"]["data"]["content"][0]["text"]
    assert f"[System: watch {wid} failed]" in text
    assert "2 consecutive errors" in text
