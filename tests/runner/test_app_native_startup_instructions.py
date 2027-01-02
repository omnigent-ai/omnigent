"""Native startup carries author text and stable guidance, without turn metadata."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.runner import session_instructions as saved_instructions
from omnigent.runner.app import (
    ResolvedSpec,
    _native_startup_instructions_from_spec,
)
from omnigent.runner.native.orchestration import _opencode_session_instructions_from_spec
from omnigent.runtime.project_instructions_notice import FACTORY_PROJECT_NOTICE_HEADING
from omnigent.runtime.prompt import WORKSPACE_IMAGE_INSTRUCTION
from omnigent.spec.types import AgentSpec, ExecutorSpec


def _spec(instructions: str | None) -> AgentSpec:
    """Build a minimal agent spec carrying *instructions*."""
    return AgentSpec(
        spec_version=1,
        name="claude_code",
        instructions=instructions,
        executor=ExecutorSpec(),
    )


@pytest.mark.parametrize(
    ("instructions", "expected"),
    [
        ("Be a concise assistant.", f"Be a concise assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"),
        (None, WORKSPACE_IMAGE_INSTRUCTION),
        ("   \n  ", WORKSPACE_IMAGE_INSTRUCTION),
    ],
    ids=["present", "absent", "whitespace-only"],
)
def test_native_startup_instructions_from_spec(instructions: str | None, expected: str) -> None:
    """Author text is preserved and every startup receives image guidance."""
    assert _native_startup_instructions_from_spec(_spec(instructions)) == expected


def test_native_startup_instructions_from_spec_none_spec() -> None:
    """A missing spec still receives stable image guidance."""
    assert _native_startup_instructions_from_spec(None) == WORKSPACE_IMAGE_INSTRUCTION


@pytest.mark.parametrize("has_spec", [False, True])
def test_opencode_startup_carries_image_guidance(has_spec: bool) -> None:
    """OpenCode's session snapshot carries guidance even without authored text."""
    result = _opencode_session_instructions_from_spec(_spec(None) if has_spec else None)
    assert result is not None
    assert result.count(WORKSPACE_IMAGE_INSTRUCTION) == 1


def test_native_startup_instructions_from_spec_resolved_wrapper() -> None:
    """A ResolvedSpec wrapper unwraps to the same instructions text."""
    wrapped = ResolvedSpec(spec=_spec("Be a concise assistant."), workdir=Path("/tmp"))
    assert _native_startup_instructions_from_spec(wrapped) == (
        f"Be a concise assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )


def test_native_startup_instructions_from_spec_never_returns_stripped_form() -> None:
    """The original resolved text is preserved verbatim, not the stripped form."""
    padded = "  Keep leading/trailing whitespace exactly.  "
    assert _native_startup_instructions_from_spec(_spec(padded)) == (
        f"{padded}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )


# ─── Composed startup instructions (stable text, notes, memory guidance) ─


@pytest.fixture
def memory_guidance(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """Stub the memory index fetch and record each call."""
    calls: list[tuple[object, ...]] = []

    async def _guidance(*args: object, workspace: object = None) -> str:
        calls.append((*args, workspace))
        return "MEMORY GUIDANCE"

    monkeypatch.setattr("omnigent.runner.native.orchestration.memory_startup_guidance", _guidance)
    return calls


@pytest.mark.asyncio
async def test_startup_instructions_join_stable_text_notes_and_memory_in_order(
    memory_guidance: list[tuple[object, ...]],
) -> None:
    from omnigent.runner.native.orchestration import _native_startup_instructions

    spec = _spec("Be a concise assistant.")
    client = object()

    text = await _native_startup_instructions(
        spec, client, "sess", "ROUTING NOTE", None, workspace="/work/omnigent"
    )

    assert text == (
        f"Be a concise assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
        "\n\nROUTING NOTE\n\nMEMORY GUIDANCE"
    )
    # The workspace reaches the guidance, which names the session's project from it.
    assert memory_guidance == [(client, "sess", spec, "/work/omnigent")]


@pytest.mark.asyncio
async def test_startup_instructions_end_with_the_session_instructions(
    memory_guidance: list[tuple[object, ...]], latest_instructions: dict[str, str]
) -> None:
    from omnigent.runner.native.orchestration import _native_startup_instructions

    spec = _spec("Be a concise assistant.")
    without = await _native_startup_instructions(spec, None, "sess", "ROUTING NOTE")
    assert without == (
        f"Be a concise assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
        "\n\nROUTING NOTE\n\nMEMORY GUIDANCE"
    )

    latest_instructions["other-session"] = "Not this session's."
    assert await _native_startup_instructions(spec, None, "sess", "ROUTING NOTE") == without
    latest_instructions["sess"] = "Project guidance."
    assert await _native_startup_instructions(spec, None, "sess", "ROUTING NOTE") == (
        f"{without}\n\nProject guidance."
    )


@pytest.mark.parametrize("text", [None, "Project guidance.", FACTORY_PROJECT_NOTICE_HEADING])
async def test_startup_notice_key_failure_keeps_normal_instructions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_guidance: list[tuple[object, ...]],
    latest_instructions: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    text: str | None,
) -> None:
    from omnigent.runner.native.orchestration import _native_startup_instructions
    from omnigent.runtime import project_instructions_notice as notice

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    key_path = tmp_path / "project-instructions.key"
    key_path.mkdir()
    read_key = Mock(wraps=notice._read_key)
    monkeypatch.setattr(notice, "_read_key", read_key)
    for state in ("_given", "_pending", "_launch_nonce"):
        monkeypatch.setattr(saved_instructions, state, {})
    for state in ("_prompt_channel", "_notice_servers"):
        monkeypatch.setattr(saved_instructions, state, set())
    saved_instructions.remember_notice_server("sess", True)
    if text is not None:
        saved_instructions.remember_session_instructions("sess", text)

    result = await _native_startup_instructions(_spec("Authored text."), None, "sess")

    assert result == (
        f"Authored text.\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n\nMEMORY GUIDANCE"
        + (f"\n\n{text}" if text else "")
    )
    assert read_key.called is (text == FACTORY_PROJECT_NOTICE_HEADING)
    assert ("Could not initialize project instructions notice key" in caplog.text) is (
        text == FACTORY_PROJECT_NOTICE_HEADING
    )
    assert str(key_path) not in caplog.text
    assert not saved_instructions.uses_prompt_channel("sess")
    assert saved_instructions.session_instructions_nonce("sess") is None
    saved_instructions.remember_session_instructions(
        "sess", FACTORY_PROJECT_NOTICE_HEADING + "\nNew mandate."
    )
    assert saved_instructions.session_instructions_update("sess") is not None


@pytest.mark.parametrize(
    ("external_id", "write_failure", "session_instructions"),
    [
        (None, None, None),
        ("existing-cascade", None, None),
        (None, "permission", None),
        (None, "containment", None),
        (None, "cancel", None),
        (None, None, "Project guidance."),
    ],
    ids=[
        "fresh",
        "resume",
        "rule-permission",
        "rule-containment",
        "cancel",
        "session-instructions",
    ],
)
async def test_antigravity_startup_rule_is_ready_before_terminal_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_guidance: list[tuple[object, ...]],
    external_id: str | None,
    write_failure: str | None,
    session_instructions: str | None,
    latest_instructions: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The real launch composer delivers authored text, image help and memory."""
    from omnigent.harnesses.antigravity_native import bridge
    from omnigent.runner.native import orchestration

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.invalid")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.build_agy_launch",
        lambda **_kwargs: (["agy"], {}),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.gateway.wrap_agy_gateway_launch",
        lambda argv, _env: argv,
    )

    async def cancel_reader(_session_id: str) -> None:
        pass

    monkeypatch.setattr(orchestration, "_cancel_auto_forwarder_task", cancel_reader)
    labels = {bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: "startup-bridge"}
    previous_rule = None
    if write_failure is not None:
        for state in ("_given", "_pending", "_launch_nonce"):
            monkeypatch.setattr(saved_instructions, state, {})
        for state in ("_prompt_channel", "_notice_servers"):
            monkeypatch.setattr(saved_instructions, state, set())
        # The kept rule is an earlier launch's, which named that launch's nonce.
        saved_instructions.remember_notice_server("sess", True)
        saved_instructions.remember_session_instructions(
            "sess", FACTORY_PROJECT_NOTICE_HEADING + "\nOld mandate."
        )
        bridge_dir = bridge.bridge_dir_for_bridge_id("startup-bridge")
        bridge.write_agent_instructions(
            bridge_dir, saved_instructions.launch_session_instructions("sess")
        )
        previous_rule = (
            bridge.agy_gemini_dir(bridge_dir) / "config/rules/omnigent_instructions.md"
        ).read_text(encoding="utf-8")
        if write_failure != "cancel":
            error = (
                PermissionError("read-only rules")
                if write_failure == "permission"
                else ValueError("rules outside isolated directory")
            )

            def fail_write(*_args: object) -> None:
                raise error

            monkeypatch.setattr(bridge, "write_agent_instructions", fail_write)
    relays: list[dict[str, object]] = []

    async def relay(_session_id: str, **kwargs: object) -> None:
        relays.append(kwargs)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/sess"
        return httpx.Response(
            200,
            json={
                "workspace": str(workspace),
                "labels": labels,
                "external_session_id": external_id,
            },
        )

    class LaunchObserved(Exception):
        """Stop at the inert terminal boundary before any process can start."""

    captured: list[str] = []

    class Registry:
        async def launch_required_terminal(self, **_kwargs: object) -> None:
            rule = (
                bridge.agy_gemini_dir(bridge.bridge_dir_for_bridge_id("startup-bridge"))
                / "config"
                / "rules"
                / "omnigent_instructions.md"
            )
            captured.append(rule.read_text(encoding="utf-8"))
            raise LaunchObserved

    spec = _spec("Keep the session's authored instructions.")
    if session_instructions:
        latest_instructions["sess"] = session_instructions
    async with httpx.AsyncClient(
        base_url="http://server.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        context = orchestration.NativeLaunchContext(
            session_id="sess",
            resource_registry=Registry(),
            publish_event=lambda *_args: None,
            server_client=client,
            ensure_comment_relay=relay,
            agent_spec=spec,
        )
        if write_failure == "cancel":
            started = asyncio.Event()
            release = threading.Event()
            finished = threading.Event()
            loop = asyncio.get_running_loop()
            write = bridge.write_agent_instructions

            def delayed_write(directory: Path, text: str | None) -> None:
                if not started.is_set():
                    loop.call_soon_threadsafe(started.set)
                    try:
                        assert release.wait(5)
                        write(directory, text)
                    finally:
                        finished.set()
                else:
                    write(directory, text)

            monkeypatch.setattr(bridge, "write_agent_instructions", delayed_write)
            launch = asyncio.create_task(orchestration._launch_antigravity(context))

            async def relaunch() -> None:
                with pytest.raises(asyncio.CancelledError):
                    await launch
                assert saved_instructions.session_instructions_nonce("sess") is None
                latest_instructions["sess"] = FACTORY_PROJECT_NOTICE_HEADING + "\nNew mandate."
                with pytest.raises(LaunchObserved):
                    await orchestration._launch_antigravity(context)

            await asyncio.wait_for(started.wait(), 5)
            launch.cancel()
            replacement = asyncio.create_task(relaunch())
            try:
                done, _ = await asyncio.wait({launch}, timeout=0.05)
                if done:
                    # An unjoined writer can outlive the next launch's complete write.
                    await asyncio.wait_for(replacement, 5)
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 5)
                await asyncio.wait_for(replacement, 5)
            nonce = saved_instructions.session_instructions_nonce("sess")
            assert nonce and saved_instructions.uses_prompt_channel("sess")
            rule = bridge.agy_gemini_dir(bridge_dir) / "config/rules/omnigent_instructions.md"
            assert rule.read_text(encoding="utf-8") == captured[-1]
            assert f'nonce="{nonce}"' in captured[-1] and "New mandate." in captured[-1]
            assert memory_guidance == [(client, "sess", spec, workspace)] * 2
            return
        with pytest.raises(LaunchObserved):
            await orchestration._launch_antigravity(context)

    if write_failure is not None:
        assert captured == [previous_rule]
        assert "Could not write Antigravity startup instructions" in caplog.text
        # The process kept the old note, so a later edit gets no block and stays pending.
        assert not saved_instructions.uses_prompt_channel("sess")
        assert saved_instructions.session_instructions_nonce("sess") is None
        saved_instructions.remember_session_instructions(
            "sess", FACTORY_PROJECT_NOTICE_HEADING + "\nNew mandate."
        )
        assert saved_instructions.session_instructions_update("sess") is not None
    else:
        assert captured == [
            "---\ntrigger: always_on\n---\n\n"
            f"Keep the session's authored instructions.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
            "\n\nMEMORY GUIDANCE"
            + (f"\n\n{session_instructions}" if session_instructions else "")
            + "\n"
        ]
    assert memory_guidance == [(client, "sess", spec, workspace)]
    assert relays[0]["session_labels"] == labels


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution_failure", [None, "fetch", "policy", "unexpected"])
async def test_startup_instructions_without_a_spec_ask_the_server_nothing(
    resolution_failure: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    """With no spec there are no memory tools, so the launch makes no memory request."""
    from omnigent.runner._entry import AgentSpecFetchError
    from omnigent.runner.native.orchestration import (
        _antigravity_startup_agent_spec,
        _native_startup_instructions,
    )
    from omnigent.runner.policy import AgentStartPolicyError

    error = {
        "fetch": AgentSpecFetchError("bundle unavailable"),
        "policy": AgentStartPolicyError("startup", "denied"),
        "unexpected": RuntimeError("unexpected resolver failure"),
    }.get(resolution_failure or "")

    async def resolve(session_id: str) -> None:
        assert session_id == "sess"
        if error is not None:
            raise error

    if resolution_failure in ("policy", "unexpected"):
        assert error is not None
        with pytest.raises(type(error)) as raised:
            await _antigravity_startup_agent_spec("sess", resolve)
        assert raised.value is error
        assert "preparing framework guidance" not in caplog.text
        return

    spec = await _antigravity_startup_agent_spec("sess", resolve)
    assert spec is None
    assert ("preparing framework guidance" in caplog.text) is (resolution_failure == "fetch")

    class _NoCalls:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"unexpected server call: {name}")

    assert await _native_startup_instructions(
        spec, _NoCalls(), "sess"
    ) == _native_startup_instructions_from_spec(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("instructions", ["  Keep this whitespace.  ", None])
async def test_startup_instructions_without_memory_are_unchanged(
    monkeypatch: pytest.MonkeyPatch, instructions: str | None
) -> None:
    """With memory unavailable the result is the pre-memory value, byte for byte."""
    from omnigent.runner.native.orchestration import _native_startup_instructions

    async def _no_memory(*_args: object, workspace: object = None) -> None:
        return None

    monkeypatch.setattr("omnigent.runner.native.orchestration.memory_startup_guidance", _no_memory)
    spec = _spec(instructions)

    assert await _native_startup_instructions(
        spec, None, "sess"
    ) == _native_startup_instructions_from_spec(spec)


def _memory_spec() -> AgentSpec:
    from omnigent.spec.types import ToolGroupsConfig

    return AgentSpec(
        spec_version=1,
        name="claude_code",
        executor=ExecutorSpec(),
        tool_groups=ToolGroupsConfig(memory=True),
    )


async def test_prefetched_memory_guidance_is_awaited_instead_of_read_again() -> None:
    """Composition started while the prefetch is pending waits for it, with no second read."""
    import asyncio

    from omnigent.runner import tool_dispatch
    from omnigent.runner.native import orchestration

    spec = _memory_spec()
    requests: list[httpx.Request] = []
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        await release.wait()
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        return httpx.Response(
            200, json={"entries": [{"path": "/user/role", "description": "x", "updated_at": 1}]}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server.test"
    ) as client:
        task = orchestration._start_memory_guidance_prefetch(
            spec, client, "s1", workspace=None, memory_suppressed=False
        )
        assert task is not None
        # The launch's own capability check runs while the prefetch is still pending.
        has_memory = asyncio.create_task(tool_dispatch._server_has_memory(client))
        compose = asyncio.create_task(
            orchestration._native_startup_instructions(
                spec, client, "s1", "launch note", memory_guidance_task=task
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        assert not compose.done()
        assert [r.url.path for r in requests] == ["/v1/info"]
        release.set()
        text = await compose
        assert await has_memory is True
        guidance = await task
        assert guidance is not None
        assert text.index("launch note") < text.index(guidance)
        assert text.endswith(guidance)
        assert [r.url.path for r in requests].count("/v1/info") == 1
        assert [r.url.path for r in requests].count("/v1/memory/entries") == 3


async def test_discarding_a_memory_prefetch_cancels_and_drains_it() -> None:
    import asyncio

    from omnigent.runner.native import orchestration

    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return httpx.Response(200, json={"memory": True, "entries": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server.test"
    ) as client:
        task = orchestration._start_memory_guidance_prefetch(
            _memory_spec(), client, "s1", workspace=None, memory_suppressed=False
        )
        assert task is not None
        await asyncio.sleep(0)
        await orchestration._discard_memory_guidance_prefetch(task)
        assert task.cancelled()
        await orchestration._discard_memory_guidance_prefetch(None)
