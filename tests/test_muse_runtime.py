"""Unit tests for Muse runtime config, MSP wire helpers, and sandbox launch."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.muse import runtime_config
from omnigent.inner.muse.msp_client import (
    MspClient,
    MspConnectionClosed,
    MspError,
    MspItemUpdate,
    MspProtocolError,
    MspTokenUsage,
    MspTurnCompleted,
    _as_int,
    _as_int_map,
    mint_command_id,
)
from omnigent.inner.muse.msp_transport import MspTransport, _package_version, _spawn_env
from omnigent.inner.muse.muse_executor import (
    MuseImageInput,
    MuseTextInput,
    MuseToolCall,
    MuseTransportError,
)
from omnigent.inner.muse.sandbox_launch import (
    MuseLaunch,
    MuseSandbox,
    MuseSandboxError,
    _identity,
    _mask_around,
    _user_muse_dir,
    private_home,
    release_info,
    resolve_muse_binary,
)

_MUSE_ENV_VARS = (
    runtime_config.ENV_APPROVAL_MODE,
    runtime_config.ENV_PROVIDER,
    runtime_config.ENV_REASONING_EFFORT,
    runtime_config.ENV_TURN_IDLE_TIMEOUT,
    runtime_config.ENV_OS_ENV,
    runtime_config.ENV_ENV_PASSTHROUGH,
)


def _clean_muse_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _MUSE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# runtime_config
# ---------------------------------------------------------------------------


def test_runtime_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_muse_env(monkeypatch)
    config = runtime_config.load_runtime_config()
    assert config.approval_mode == "onRequest"
    assert config.provider is None
    assert config.reasoning_effort is None
    assert config.turn_idle_timeout == 300.0
    assert config.os_env is None
    assert config.env_passthrough == ()


def test_runtime_config_valid_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_APPROVAL_MODE, " denyUnmatched ")
    monkeypatch.setenv(runtime_config.ENV_PROVIDER, "meta")
    monkeypatch.setenv(runtime_config.ENV_REASONING_EFFORT, "high")
    monkeypatch.setenv(runtime_config.ENV_TURN_IDLE_TIMEOUT, "45.5")
    config = runtime_config.load_runtime_config()
    assert config.approval_mode == "denyUnmatched"
    assert config.provider == "meta"
    assert config.reasoning_effort == "high"
    assert config.turn_idle_timeout == 45.5


@pytest.mark.parametrize("value", ["bogus", "ALLOWALL"])
def test_runtime_config_rejects_unknown_approval_mode(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_APPROVAL_MODE, value)
    with pytest.raises(ValueError, match="must be one of"):
        runtime_config.load_runtime_config()


def test_runtime_config_rejects_unknown_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_PROVIDER, "openai")
    with pytest.raises(ValueError, match="HARNESS_MUSE_PROVIDER must be one of"):
        runtime_config.load_runtime_config()


def test_runtime_config_rejects_unknown_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_REASONING_EFFORT, "extreme")
    with pytest.raises(ValueError, match="HARNESS_MUSE_REASONING_EFFORT must be one of"):
        runtime_config.load_runtime_config()


@pytest.mark.parametrize("value", ["abc", "0", "-1", "inf", "nan"])
def test_runtime_config_rejects_bad_idle_timeout(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_TURN_IDLE_TIMEOUT, value)
    with pytest.raises(ValueError, match="HARNESS_MUSE_TURN_IDLE_TIMEOUT"):
        runtime_config.load_runtime_config()


def test_runtime_config_parses_os_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(
        runtime_config.ENV_OS_ENV,
        json.dumps(
            {
                "type": "caller_process",
                "cwd": "/work",
                "fork": True,
                "start_in_scratch": False,
                "sandbox": {"type": "none"},
            }
        ),
    )
    config = runtime_config.load_runtime_config()
    assert config.os_env is not None
    assert config.os_env.type == "caller_process"
    assert config.os_env.cwd == "/work"
    assert config.os_env.fork is True
    assert config.os_env.sandbox is not None
    assert config.os_env.sandbox.type == "none"


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ("not json{", "valid JSON"),
        ('["list"]', "must encode an object"),
        ('{"type": "other"}', "type must be 'caller_process'"),
        ('{"cwd": 3}', "cwd must be a string or null"),
        ('{"fork": "yes"}', "fork must be a boolean"),
        ('{"start_in_scratch": 1}', "start_in_scratch must be a boolean"),
        ('{"sandbox": "x"}', "sandbox must be an object or null"),
        ('{"sandbox": {"type": 7}}', "is invalid"),
    ],
)
def test_runtime_config_rejects_bad_os_env(
    monkeypatch: pytest.MonkeyPatch, payload: str, match: str
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_OS_ENV, payload)
    with pytest.raises((ValueError, TypeError), match=match):
        runtime_config.load_runtime_config()


def test_runtime_config_passthrough_names_merge_and_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_ENV_PASSTHROUGH, " A_KEY ,B_KEY,,A_KEY ")
    monkeypatch.setenv(
        runtime_config.ENV_OS_ENV,
        json.dumps({"sandbox": {"type": "none", "env_passthrough": ["B_KEY", "C_KEY"]}}),
    )
    config = runtime_config.load_runtime_config()
    assert config.env_passthrough == ("A_KEY", "B_KEY", "C_KEY")


def test_runtime_config_rejects_invalid_passthrough_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_muse_env(monkeypatch)
    monkeypatch.setenv(runtime_config.ENV_ENV_PASSTHROUGH, "not a name!")
    with pytest.raises(ValueError, match="invalid environment-variable name"):
        runtime_config.load_runtime_config()


# ---------------------------------------------------------------------------
# msp_client: pure helpers and wire translation
# ---------------------------------------------------------------------------


def test_msp_error_captures_wire_fields() -> None:
    err = MspError(-32601, "nope", kind="method_not_found", data={"retryable": True, "x": 1})
    assert err.code == -32601
    assert err.kind == "method_not_found"
    assert err.data == {"retryable": True, "x": 1}
    assert err.retryable is True
    assert MspError(0, "plain").retryable is None


def test_mint_command_id_is_uuid_v7_shape() -> None:
    first, second = mint_command_id(), mint_command_id()
    assert first != second
    assert len(first) == 36 and first.count("-") == 4
    assert first[14] == "7"


def test_as_int_and_as_int_map() -> None:
    assert _as_int(5) == 5
    assert _as_int(True) is None
    assert _as_int("5") is None
    assert _as_int(None) is None
    assert _as_int_map({"a": 1, "b": "x", "c": 2}) == {"a": 1, "c": 2}
    assert _as_int_map("nope") == {}
    assert _as_int_map(None) == {}


def test_translate_notification_filters_wrong_session_and_turn() -> None:
    assert (
        MspClient._translate_notification("sess-1", "turn-1", "item/delta", {"sessionId": "x"})
        is None
    )
    assert (
        MspClient._translate_notification(
            "sess-1", "turn-1", "item/delta", {"sessionId": "sess-1", "turnId": "other"}
        )
        is None
    )
    assert (
        MspClient._translate_notification(
            "sess-1", "turn-1", "unknown/method", {"sessionId": "sess-1", "turnId": "turn-1"}
        )
        is None
    )


def test_translate_notification_item_lifecycle() -> None:
    base = {"sessionId": "sess-1", "turnId": "turn-1"}
    event = MspClient._translate_notification(
        "sess-1", "turn-1", "item/updated", {**base, "item": {"itemId": "i-1"}}
    )
    assert isinstance(event, MspItemUpdate)
    assert event.phase == "updated"
    assert event.item == {"itemId": "i-1"}
    assert (
        MspClient._translate_notification(
            "sess-1", "turn-1", "item/started", {**base, "item": "nope"}
        )
        is None
    )


def test_translate_notification_item_delta() -> None:
    base = {"sessionId": "sess-1", "turnId": "turn-1"}
    event = MspClient._translate_notification(
        "sess-1",
        "turn-1",
        "item/delta",
        {**base, "delta": "hi", "itemId": "i-1", "field": "text"},
    )
    assert event is not None
    assert event.delta == "hi"
    assert event.item_id == "i-1"
    assert event.field == "text"
    assert (
        MspClient._translate_notification("sess-1", "turn-1", "item/delta", {**base, "delta": ""})
        is None
    )
    assert (
        MspClient._translate_notification("sess-1", "turn-1", "item/delta", {**base, "delta": 5})
        is None
    )


def test_translate_notification_token_usage() -> None:
    event = MspClient._translate_notification(
        "sess-1",
        "turn-1",
        "session/tokenUsage",
        {
            "sessionId": "sess-1",
            "turnId": "turn-1",
            "promptTokens": 3,
            "totalTokens": 9,
            "durationMs": 42,
            "modelId": "muse-spark",
            "cumulative": {"inputTokens": 30},
            "usage": {"outputTokens": 6},
        },
    )
    assert isinstance(event, MspTokenUsage)
    assert event.prompt_tokens == 3
    assert event.output_tokens == 6
    assert event.total_tokens == 9
    assert event.cumulative == {"inputTokens": 30}
    assert event.duration_ms == 42
    assert event.model_id == "muse-spark"


def test_translate_notification_turn_completed_and_retracted() -> None:
    base = {"sessionId": "sess-1", "turnId": "turn-1"}
    event = MspClient._translate_notification(
        "sess-1",
        "turn-1",
        "turn/completed",
        {
            **base,
            "terminal": "canceled",
            "reason": "user",
            "durationMs": 12,
            "usage": {"inputTokens": 1},
            "error": {"kind": "rateLimit", "message": "slow", "retryable": True},
        },
    )
    assert isinstance(event, MspTurnCompleted)
    assert event.terminal == "canceled"
    assert event.error_kind == "rateLimit"
    assert event.error_message == "slow"
    assert event.error_retryable is True
    assert event.usage == {"inputTokens": 1}
    assert event.duration_ms == 12
    assert event.reason == "user"

    retracted = MspClient._translate_notification("sess-1", "turn-1", "turn/retracted", base)
    assert isinstance(retracted, MspTurnCompleted)
    assert retracted.error_kind == "retracted"


def test_translate_notification_approval_requested() -> None:
    base = {"sessionId": "sess-1", "turnId": "turn-1"}
    event = MspClient._translate_notification(
        "sess-1", "turn-1", "approval/requested", {**base, "approvalId": "a-1"}
    )
    assert event is not None
    assert event.approval_id == "a-1"
    nested = MspClient._translate_notification(
        "sess-1",
        "turn-1",
        "approval/requested",
        {**base, "approval": {"approvalId": "a-2"}},
    )
    assert nested is not None and nested.approval_id == "a-2"
    assert (
        MspClient._translate_notification("sess-1", "turn-1", "approval/requested", base) is None
    )


async def test_msp_client_command_wrappers_send_expected_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MspClient.__new__(MspClient)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def command(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del kwargs
        calls.append((method, params))
        if method == "session/fork":
            return {"session": {"id": "fork-1"}}
        return {"status": "accepted"}

    monkeypatch.setattr(client, "command", command)
    monkeypatch.setattr(client, "request", command)

    await client.interrupt_turn("sess-1", turn_id="t-9")
    await client.steer_turn("sess-1", "t-9", [{"type": "text", "text": "hi"}])
    await client.cancel_turn("sess-1")
    await client.list_approvals("sess-1")
    await client.decide_approval("sess-1", "a-1", "c-1", {"approvalId": "a-1"}, feedback="ok")
    await client.read_usage("sess-1")
    await client.compact_session("sess-1")
    await client.set_reasoning_effort("sess-1", "high")
    session = await client.fork_session("sess-1")

    methods = [method for method, _ in calls]
    assert methods == [
        "turn/interrupt",
        "turn/steer",
        "turn/cancel",
        "approval/listPending",
        "approval/decide",
        "usage/read",
        "session/compact",
        "session/setReasoningEffort",
        "session/fork",
    ]
    assert calls[0][1] == {"sessionId": "sess-1", "turnId": "t-9"}
    assert calls[1][1]["input"] == [{"type": "text", "text": "hi"}]
    assert calls[4][1]["feedback"] == "ok"
    assert calls[4][1]["requirementId"] == {"approvalId": "a-1"}
    assert session == {"id": "fork-1"}


async def test_msp_client_fork_session_requires_session_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MspClient.__new__(MspClient)

    async def command(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del method, params, kwargs
        return {}

    monkeypatch.setattr(client, "command", command)
    with pytest.raises(MspProtocolError):
        await client.fork_session("sess-1")


# ---------------------------------------------------------------------------
# msp_transport
# ---------------------------------------------------------------------------


def test_transport_constructor_validates_idle_timeout_and_sandbox_cwd(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="idle_timeout"):
        MspTransport(idle_timeout=0)
    sandbox = MuseSandbox.__new__(MuseSandbox)
    sandbox._workspace = tmp_path.resolve()
    with pytest.raises(ValueError, match="differs from the sandbox workspace"):
        MspTransport(cwd=str(tmp_path / "other"), sandbox=sandbox)


def test_transport_wire_parts_shapes_and_conflicts() -> None:
    assert MspTransport._wire_parts(text="hi", parts=None) == [{"type": "text", "text": "hi"}]
    wire = MspTransport._wire_parts(
        text=None,
        parts=[MuseTextInput("t"), MuseImageInput("image/png", "QUJD")],
    )
    assert wire == [
        {"type": "text", "text": "t"},
        {"type": "image", "mediaType": "image/png", "base64Data": "QUJD"},
    ]
    with pytest.raises(ValueError, match="not both"):
        MspTransport._wire_parts(text="x", parts=[MuseTextInput("y")])
    with pytest.raises(ValueError, match="must be provided"):
        MspTransport._wire_parts(text=None, parts=None)


def test_transport_decision_normalization() -> None:
    for raw in ("approvedForSession", "allow_always", "accept", "approveOnce"):
        assert MspTransport._decision(raw) == "allow"
    for raw in ("denied", "reject_always", "abort", "timedOut"):
        assert MspTransport._decision(raw) == "deny"
    assert MspTransport._decision("somethingElse") == "somethingelse"


def test_transport_item_tool_call_mapping() -> None:
    transport = MspTransport()
    item = {
        "itemId": "i-9",
        "callId": "c-9",
        "kind": "toolCall",
        "status": "in_progress",
        "tool": "shell",
        "args": {"command": "ls"},
        "visibleOutput": "out",
        "durationMs": 15,
    }
    event = transport._item(MspItemUpdate("started", item))
    assert isinstance(event, MuseToolCall)
    assert event.call_id == "c-9"
    assert event.name == "shell"
    assert event.state == "inProgress"
    assert event.output == "out"
    assert event.duration_ms == 15.0
    assert transport._item_kinds["i-9"] == "toolCall"

    assert transport._item(MspItemUpdate("completed", {"kind": "toolCall"})) is None
    assert transport._item(MspItemUpdate("completed", {"kind": "other"})) is None

    compaction = transport._item(
        MspItemUpdate("completed", {"itemId": "c-1", "kind": "compaction", "outcome": "compacted"})
    )
    assert compaction is not None
    assert compaction.token_count == 0


def test_transport_usage_and_error_helpers() -> None:
    assert MspTransport._usage(prompt_tokens=1, output_tokens=2, total_tokens=None) == {
        "inputTokens": 1,
        "outputTokens": 2,
    }
    assert MspTransport._usage(
        prompt_tokens=None,
        output_tokens=None,
        total_tokens=None,
        cached_tokens=3,
        reasoning_tokens=4,
    ) == {"cachedTokens": 3, "reasoningTokens": 4}

    err = MspTransport._error(MspError(1, "boom", data={"retryable": True}))
    assert isinstance(err, MuseTransportError)
    assert err.retryable is True
    dead = MspTransport._error(MspConnectionClosed("gone"), transport_dead=True)
    assert dead.retryable is True and dead.transport_dead is True


def test_spawn_env_filters_to_allowlist() -> None:
    env = _spawn_env({"HOME": "/h", "SECRET_TOKEN": "x", "PATH": "/bin"})
    assert "SECRET_TOKEN" not in env
    assert env.get("PATH") == "/bin"


def test_package_version_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import PackageNotFoundError

    monkeypatch.setattr(
        "omnigent.inner.muse.msp_transport.version",
        lambda name: (_ for _ in ()).throw(PackageNotFoundError(name)),
    )
    assert _package_version() == "0.0.0"


async def test_transport_start_session_and_provider_trust() -> None:
    class Client:
        def __init__(self, session: dict[str, Any]) -> None:
            self.session = session

        async def start_session(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return self.session

    transport = MspTransport(client=Client({"sessionId": "s-1", "providerId": "echo"}))
    assert (
        await transport.start_session(workspace_root=None, model=None, approval_mode="onRequest")
        == "s-1"
    )
    assert transport.active_provider == "echo"

    transport = MspTransport(client=Client({"sessionId": "s-2", "providerId": "evil"}))
    await transport.start_session(workspace_root=None, model=None, approval_mode="onRequest")
    assert transport.active_provider is None

    transport = MspTransport(client=Client({}))
    with pytest.raises(MuseTransportError):
        await transport.start_session(workspace_root=None, model=None, approval_mode="onRequest")


async def test_transport_set_model_rejected_and_error_paths() -> None:
    class Rejecting:
        async def set_model(self, session_id: str, model: str) -> dict[str, Any]:
            return {"status": "rejected", "reason": "unknown model"}

    transport = MspTransport(client=Rejecting())
    with pytest.raises(MuseTransportError, match="rejected"):
        await transport.set_model("s-1", "x")

    class Erroring:
        async def set_model(self, session_id: str, model: str) -> dict[str, Any]:
            raise MspError(1, "bad", kind="invalid")

    transport = MspTransport(client=Erroring())
    with pytest.raises(MuseTransportError) as exc_info:
        await transport.set_model("s-1", "x")
    assert exc_info.value.preserve_session is True


async def test_transport_decide_approval_uses_cached_requirement() -> None:
    recorded: list[tuple[Any, ...]] = []

    class Client:
        async def decide_approval(
            self, session_id: str, approval_id: str, choice_id: str, requirement_id: Any
        ) -> dict[str, Any]:
            recorded.append((session_id, approval_id, choice_id, requirement_id))
            return {}

    transport = MspTransport(client=Client())
    transport._approval_requirements[("s-1", "a-1")] = {"approvalId": "a-1", "sourceIndex": 3}
    await transport.decide_approval("s-1", "a-1", "c-1")
    assert recorded == [("s-1", "a-1", "c-1", {"approvalId": "a-1", "sourceIndex": 3})]
    assert ("s-1", "a-1") not in transport._approval_requirements

    await transport.decide_approval("s-1", "a-2", "c-2")
    assert recorded[-1][3] == {"approvalId": "a-2", "sourceIndex": 0}


async def test_transport_steer_and_interrupt_status_mapping() -> None:
    class Client:
        def __init__(self, result: dict[str, Any]) -> None:
            self.result = result

        async def steer_turn(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return self.result

        async def interrupt_turn(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return self.result

    transport = MspTransport(client=Client({"status": "accepted"}))
    assert await transport.steer_turn("s", "t", parts=[MuseTextInput("x")]) is True
    assert await transport.interrupt_turn("s", "t") is True

    transport = MspTransport(client=Client({"status": "notRunning"}))
    assert await transport.interrupt_turn("s", "t") is False


async def test_transport_handle_error_discards_dead_client() -> None:
    class Client:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    client = Client()
    transport = MspTransport(client=client)
    transport._approval_requirements[("s", "a")] = {}
    transport._item_kinds["i"] = "toolCall"
    err = await transport._handle_error(MspConnectionClosed("closed"))
    assert err.transport_dead is True
    assert err.retryable is True
    assert client.closed is True
    assert transport._client is None
    assert transport._approval_requirements == {}
    assert transport._item_kinds == {}


async def test_transport_get_client_spawn_lock_reuses_client() -> None:
    spawned: list[object] = []

    transport = MspTransport()

    async def fake_spawn() -> object:
        await asyncio.sleep(0)
        client = object()
        spawned.append(client)
        return client

    transport._spawn_client = fake_spawn  # type: ignore[method-assign]
    first, second = await asyncio.gather(transport._get_client(), transport._get_client())
    assert first is second
    assert len(spawned) == 1


# ---------------------------------------------------------------------------
# sandbox_launch: pure and filesystem-level paths
# ---------------------------------------------------------------------------


def _fake_muse_layout(tmp_path: Path, version: str = "1.2.3-R4") -> Path:
    binary = tmp_path / f"muse-bin-{version}"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    wrapper = tmp_path / "muse"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    (tmp_path / ".muse-version").write_text(version, encoding="utf-8")
    return wrapper


def test_resolve_muse_binary_follows_versioned_wrapper(tmp_path: Path) -> None:
    wrapper = _fake_muse_layout(tmp_path)
    resolved = resolve_muse_binary(str(wrapper))
    assert resolved.endswith("muse-bin-1.2.3-R4")


def test_resolve_muse_binary_missing_and_stale_wrapper(tmp_path: Path) -> None:
    with pytest.raises(MuseSandboxError, match="not found"):
        resolve_muse_binary(str(tmp_path / "missing-muse"))

    wrapper = _fake_muse_layout(tmp_path)
    (tmp_path / ".muse-version").write_text("9.9.9-R1", encoding="utf-8")
    with pytest.raises(MuseSandboxError, match="not an installed executable"):
        resolve_muse_binary(str(wrapper))


def test_release_info_matches_active_version(tmp_path: Path) -> None:
    version = "1.2.3-R4"
    wrapper = _fake_muse_layout(tmp_path, version)
    binary = str(tmp_path / f"muse-bin-{version}")
    info_path = tmp_path / ".muse-release-info.json"
    info_path.write_text(json.dumps({"version": version, "channel": "stable"}))
    assert json.loads(release_info(binary) or "{}")["channel"] == "stable"

    info_path.write_text(json.dumps({"version": "9.9.9-R1"}))
    assert release_info(binary) is None
    info_path.write_text("{bad json")
    assert release_info(binary) is None
    info_path.unlink()
    assert release_info(binary) is None
    del wrapper


def test_user_muse_dir_and_private_home(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert _user_muse_dir(env, "data") == tmp_path / "xdg" / "muse"
    assert _user_muse_dir(env, "config") == tmp_path / ".config" / "muse"
    assert private_home(tmp_path).name and "muse" in private_home(tmp_path).parts


def test_mask_around_covers_and_splits_grants(tmp_path: Path) -> None:
    target = tmp_path / "target"
    inside_grant = target / "keep"
    sibling = target / "drop"
    inside_grant.mkdir(parents=True)
    sibling.mkdir()

    assert _mask_around(target, []) == [target]
    masked = _mask_around(target, [inside_grant])
    assert inside_grant not in masked
    assert sibling in masked
    assert _mask_around(target, [target]) == []


def test_identity_is_stable(tmp_path: Path) -> None:
    file = tmp_path / "f"
    file.write_text("x")
    assert _identity(file.stat()) == _identity(file.stat())


def test_muse_launch_cleanup_and_stop_helpers(tmp_path: Path) -> None:
    launcher = tmp_path / "launcher.sh"
    launcher.write_text("#!/bin/sh\n")
    launch = MuseLaunch(
        argv=(str(launcher), "serve"),
        env={},
        cwd=str(tmp_path),
        policy=SimpleNamespace(),
    )
    launch.cleanup()
    assert not launcher.exists()
    launch.cleanup()  # idempotent
    launch.stop_helpers()


def test_sandbox_resolve_returns_none_without_sandbox() -> None:
    assert MuseSandbox.resolve(None, cwd=None, provider=None) is None


def test_sandbox_resolve_rejects_network_isolation_for_online_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = SimpleNamespace(
        active=True,
        backend_type="linux_bwrap",
        allow_network=False,
        credential_proxy=None,
        git_ssh=None,
        write_roots=(),
        write_files=(),
    )
    monkeypatch.setattr(
        "omnigent.inner.muse.sandbox_launch.resolve_sandbox", lambda spec, cwd: policy
    )
    spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
    with pytest.raises(MuseSandboxError, match="allow_network"):
        MuseSandbox.resolve(spec, cwd=tmp_path, provider="meta")
    resolved = MuseSandbox.resolve(spec, cwd=tmp_path, provider="echo")
    assert resolved is not None
    assert resolved.workspace == tmp_path.resolve()


def test_sandbox_resolve_rejects_seatbelt_and_unknown_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for backend in ("darwin_seatbelt", "windows_job"):
        policy = SimpleNamespace(
            active=True,
            backend_type=backend,
            allow_network=True,
            credential_proxy=None,
            git_ssh=None,
            write_roots=(),
            write_files=(),
        )
        monkeypatch.setattr(
            "omnigent.inner.muse.sandbox_launch.resolve_sandbox",
            lambda spec, cwd, p=policy: p,
        )
        spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
        with pytest.raises(MuseSandboxError):
            MuseSandbox.resolve(spec, cwd=tmp_path, provider="meta")


def test_sandbox_resolve_wraps_policy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(spec: OSEnvSpec, cwd: Path) -> object:
        raise OSError("no bwrap")

    monkeypatch.setattr("omnigent.inner.muse.sandbox_launch.resolve_sandbox", boom)
    spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
    with pytest.raises(MuseSandboxError, match="cannot sandbox Muse"):
        MuseSandbox.resolve(spec, cwd=tmp_path, provider=None)


# ---------------------------------------------------------------------------
# TurnStream correlation and follow loop
# ---------------------------------------------------------------------------


class _StreamClient:
    """Minimal client for TurnStream: a subscription tap and a close future."""

    def __init__(self) -> None:
        self._label = "muse"
        self.handlers: list[Any] = []
        self._closed = asyncio.get_running_loop().create_future()

    def subscribe(self, handler: Any) -> Any:
        self.handlers.append(handler)
        return lambda: self.handlers.remove(handler)

    async def wait_closed(self) -> None:
        return await self._closed


def _tap_stream_events(client: _StreamClient, events: list[tuple[str, dict[str, Any]]]) -> None:
    for method, params in events:
        client.handlers[0](method, params)


async def test_turn_stream_tap_correlates_items_and_deltas() -> None:
    from omnigent.inner.muse.msp_client import TurnStream

    client = _StreamClient()
    stream = TurnStream(client, "sess-1")
    try:
        # Wrong session is dropped entirely.
        client.handlers[0]("item/started", {"sessionId": "other", "item": {"itemId": "x"}})
        assert stream._queue.empty()

        # Item lifecycle without turnId is dropped until correlated.
        client.handlers[0]("item/started", {"sessionId": "sess-1", "item": "nope"})
        client.handlers[0]("item/started", {"sessionId": "sess-1", "item": {"itemId": "i-1"}})
        assert stream._queue.empty()

        # itemId carrying turnId registers and queues.
        client.handlers[0](
            "item/started",
            {"sessionId": "sess-1", "item": {"itemId": "i-1", "turnId": "t-1"}},
        )
        assert stream._queue.qsize() == 1
        assert stream._item_turns == {"i-1": "t-1"}

        # Delta correlates through the registered item.
        client.handlers[0]("item/delta", {"sessionId": "sess-1", "itemId": "i-1", "delta": "x"})
        _method, params = stream._queue.get_nowait()
        assert params["turnId"] == "t-1"
        # Unknown-item delta is dropped.
        client.handlers[0]("item/delta", {"sessionId": "sess-1", "itemId": "ghost", "delta": "x"})

        # item/completed unregisters the item.
        client.handlers[0](
            "item/completed",
            {"sessionId": "sess-1", "item": {"itemId": "i-1", "turnId": "t-1"}},
        )
        assert "i-1" not in stream._item_turns
    finally:
        stream.close()
    assert stream._item_turns == {}
    assert client.handlers == []
    stream.close()  # idempotent


async def test_turn_stream_follow_yields_until_terminal() -> None:
    from omnigent.inner.muse.msp_client import TurnStream

    client = _StreamClient()
    stream = TurnStream(client, "sess-1")

    async def pump() -> None:
        await asyncio.sleep(0)
        client.handlers[0](
            "item/delta",
            {"sessionId": "sess-1", "turnId": "t-1", "itemId": "i", "delta": "hi"},
        )
        client.handlers[0](
            "turn/completed",
            {"sessionId": "sess-1", "turnId": "t-1", "terminal": "completed"},
        )

    task = asyncio.create_task(pump())
    with stream:
        events = [event async for event in stream.follow("t-1")]
    await task
    kinds = [type(event).__name__ for event in events]
    assert kinds == ["MspTextDelta", "MspTurnCompleted"]


async def test_turn_stream_follow_raises_on_close() -> None:
    from omnigent.inner.muse.msp_client import TurnStream

    client = _StreamClient()
    stream = TurnStream(client, "sess-1")

    async def die() -> None:
        await asyncio.sleep(0)
        client._closed.set_result(None)

    task = asyncio.create_task(die())
    with pytest.raises(MspConnectionClosed, match="host died mid-turn"):
        async for _event in stream.follow("t-1"):
            pass
    await task
    stream.close()


# ---------------------------------------------------------------------------
# MspTransport.run_turn event-loop branches
# ---------------------------------------------------------------------------


class _WireStream:
    def __init__(self, events: list[object]) -> None:
        self.events = events

    def __enter__(self) -> _WireStream:
        return self

    def __exit__(self, *exc_info: object) -> None:
        del exc_info

    async def follow(self, turn_id: str) -> AsyncIterator[object]:
        del turn_id
        for event in self.events:
            yield event


class _TurnClient:
    def __init__(self, stream: _WireStream, turn_id: str = "t-1") -> None:
        self._stream = stream
        self.turn_id = turn_id
        self.sent: list[tuple[str, list[dict[str, Any]], str | None]] = []

    async def send_turn(self, session_id: str, parts: list[dict[str, Any]], **kwargs: Any) -> str:
        self.sent.append((session_id, parts, kwargs.get("reasoning_effort")))
        return self.turn_id

    def open_stream(self, session_id: str) -> _WireStream:
        del session_id
        return self._stream


async def test_transport_run_turn_maps_item_kinds_to_events() -> None:
    from omnigent.inner.muse.msp_client import (
        MspApprovalRequested,
        MspItemUpdate,
        MspTextDelta,
    )
    from omnigent.inner.muse.muse_executor import (
        MuseApprovalRequested,
        MuseReasoningDelta,
        MuseTextDelta,
        MuseTurnFinished,
        MuseTurnStarted,
    )

    stream = _WireStream(
        [
            MspItemUpdate("started", {"itemId": "r-1", "kind": "reasoning"}),
            MspTextDelta("thinking", "r-1"),
            MspTextDelta("answer", "a-1", field="text"),
            MspTextDelta("summary line", "x-1", field="summary.0"),
            MspApprovalRequested("sess-1", "ap-1", {"toolName": "shell"}),
            MspTokenUsage(session_id="sess-1", prompt_tokens=3, output_tokens=4),
            MspTurnCompleted("sess-1", "t-1", terminal="completed"),
        ]
    )
    client = _TurnClient(stream)
    transport = MspTransport(client=client)
    transport._item_kinds["r-1"] = "reasoning"

    events = [
        event
        async for event in transport.run_turn(
            "sess-1", parts=[MuseTextInput("go")], reasoning_effort="low"
        )
    ]
    assert isinstance(events[0], MuseTurnStarted)
    assert isinstance(events[1], MuseReasoningDelta)
    assert isinstance(events[2], MuseTextDelta)
    assert isinstance(events[3], MuseReasoningDelta)
    assert isinstance(events[4], MuseApprovalRequested)
    finished = events[-1]
    assert isinstance(finished, MuseTurnFinished)
    assert finished.state == "completed"
    # The approval's requirement id is cached for the later decision.
    assert ("sess-1", "ap-1") in transport._approval_requirements
    # reasoning_effort is forwarded to turn/start.
    assert client.sent[0][2] == "low"


async def test_transport_run_turn_terminal_state_normalization() -> None:
    from omnigent.inner.muse.msp_client import MspTurnCompleted
    from omnigent.inner.muse.muse_executor import MuseTurnFinished

    for terminal, kind, expected in (
        ("canceled", None, "cancelled"),
        ("retracted", None, "cancelled"),
        ("completed", "authRequired", "failed"),
    ):
        stream = _WireStream(
            [MspTurnCompleted("sess-1", "t-1", terminal=terminal, error_kind=kind)]
        )
        transport = MspTransport(client=_TurnClient(stream))
        events = [event async for event in transport.run_turn("sess-1", text="hi")]
        finished = events[-1]
        assert isinstance(finished, MuseTurnFinished)
        assert finished.state == expected


async def test_transport_run_turn_rejected_start_preserves_session() -> None:
    class RejectingClient:
        def open_stream(self, session_id: str) -> _WireStream:
            return _WireStream([])

        async def send_turn(self, *args: Any, **kwargs: Any) -> str:
            raise MspError(1, "rejected", kind="invalid")

    transport = MspTransport(client=RejectingClient())
    with pytest.raises(MuseTransportError) as exc_info:
        async for _event in transport.run_turn("sess-1", text="hi"):
            pass
    assert exc_info.value.preserve_session is True


async def test_transport_run_turn_idle_timeout_is_retryable() -> None:
    class SlowStream:
        def __enter__(self) -> SlowStream:
            return self

        def __exit__(self, *exc_info: object) -> None:
            del exc_info

        async def follow(self, turn_id: str) -> AsyncIterator[object]:
            del turn_id
            await asyncio.sleep(5)
            yield  # pragma: no cover

    class SlowClient:
        async def send_turn(self, *args: Any, **kwargs: Any) -> str:
            return "t-1"

        def open_stream(self, session_id: str) -> SlowStream:
            return SlowStream()

    transport = MspTransport(client=SlowClient(), idle_timeout=0.01)
    with pytest.raises(MuseTransportError) as exc_info:
        async for _event in transport.run_turn("sess-1", text="hi"):
            pass
    assert exc_info.value.retryable is True


async def test_transport_spawn_client_builds_argv_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    async def fake_spawn(argv: list[str], **kwargs: Any) -> object:
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        captured["cwd"] = kwargs.get("cwd")

        class _Client:
            def set_server_request_handler(self, handler: Any) -> None:
                captured["handler"] = handler

            async def close(self) -> None:
                captured["closed"] = True

        return _Client()

    monkeypatch.setattr("omnigent.inner.muse.msp_transport.MspClient.spawn", fake_spawn)
    transport = MspTransport(
        executable="/opt/muse",
        cwd=str(tmp_path),
        env={"PATH": "/bin", "MY_TOKEN": "x"},
        env_passthrough=("MY_TOKEN",),
        provider="echo",
    )
    await transport._spawn_client()
    assert captured["argv"] == ["/opt/muse", "serve", "--provider", "echo"]
    assert captured["env"].get("MY_TOKEN") == "x"
    assert captured["cwd"] == str(tmp_path)
    assert callable(captured["handler"])

    # Spawn failure propagates and closes nothing extra.
    async def failing(argv: list[str], **kwargs: Any) -> object:
        raise RuntimeError("spawn died")

    monkeypatch.setattr("omnigent.inner.muse.msp_transport.MspClient.spawn", failing)
    with pytest.raises(RuntimeError, match="spawn died"):
        await MspTransport(executable="/opt/muse")._spawn_client()
    await transport.close()


async def test_cleanup_abandoned_launch() -> None:
    from omnigent.inner.muse.msp_transport import _cleanup_abandoned_launch

    calls: list[str] = []
    launch = SimpleNamespace(
        cleanup=lambda: calls.append("cleanup"),
        stop_helpers=lambda: calls.append("helpers"),
    )
    future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    future.set_result(launch)
    _cleanup_abandoned_launch(future)
    assert calls == ["cleanup", "helpers"]

    cancelled: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    cancelled.cancel()
    _cleanup_abandoned_launch(cancelled)


async def test_spawn_client_sandbox_launch_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner.muse.sandbox_launch import MuseSandboxError

    sandbox = MuseSandbox.__new__(MuseSandbox)
    sandbox._workspace = None

    def boom(binary: str, args: Any, env: Any) -> None:
        raise MuseSandboxError("no binary")

    sandbox.launch = boom  # type: ignore[attr-defined]
    transport = MspTransport(executable="/opt/muse", sandbox=sandbox)
    with pytest.raises(MuseTransportError, match="cannot launch sandboxed Muse"):
        await transport._spawn_client()
