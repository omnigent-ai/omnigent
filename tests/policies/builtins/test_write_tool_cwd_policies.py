"""OS-tool policies gate codex apply_patch and ACP fs reads and writes like other file tools."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
from omnigent.inner.goose_executor import GooseExecutor
from omnigent.inner.goose_executor import _AcpRequestError as GooseRequestError
from omnigent.inner.qwen_executor import QwenExecutor
from omnigent.inner.qwen_executor import _AcpRequestError as QwenRequestError
from omnigent.native.native_policy_hook import hook_payload_to_evaluation_request
from omnigent.policies.builtins.orchestration import read_only_os, worktree_guard
from omnigent.policies.builtins.safety import apply_patch_targets, ask_on_os_tools
from omnigent.policies.function import _build_event
from omnigent.policies.types import Phase
from omnigent.server.routes._sessions.helpers import _build_evaluation_context

_PATCH = (
    "*** Begin Patch\n"
    "*** Update File: src/app.py\n"
    "@@\n-a\n+b\n"
    "*** Add File: ../outside.txt\n"
    "+x\n"
    "*** End Patch\n"
)


def _call(name: str, arguments: object, cwd: str | None = None) -> dict[str, object]:
    data: dict[str, object] = {"name": name, "arguments": arguments}
    if cwd is not None:
        data["cwd"] = cwd
    return {"type": "tool_call", "data": data}


def _result(decision: object) -> str:
    assert isinstance(decision, dict)
    return str(decision["result"])


def test_apply_patch_targets_reads_patch_text_and_changes() -> None:
    assert apply_patch_targets({"command": _PATCH}) == ["src/app.py", "../outside.txt"]
    assert apply_patch_targets(
        {"command": ["apply_patch", "*** Delete File: gone.py\n*** Move to: new.py"]}
    ) == [
        "gone.py",
        "new.py",
    ]
    assert apply_patch_targets(
        {
            "changes": [
                {"path": "a.py", "kind": {"type": "update", "move_path": "b.py"}},
                {"path": "c.py"},
            ]
        }
    ) == ["a.py", "b.py", "c.py"]
    assert apply_patch_targets({}) == []


def test_ask_on_os_tools_asks_for_apply_patch_and_lists_its_files() -> None:
    decision = ask_on_os_tools(_call("apply_patch", {"command": _PATCH}))
    assert _result(decision) == "ASK"
    assert "src/app.py, ../outside.txt" in str(decision["reason"])


def test_ask_on_os_tools_asks_for_acp_writes() -> None:
    assert _result(ask_on_os_tools(_call("write_text_file", {"path": "notes.md"}))) == "ASK"


def test_ask_on_os_tools_asks_for_acp_reads_and_names_the_path() -> None:
    decision = ask_on_os_tools(_call("read_text_file", {"path": "/home/user/.ssh/id_rsa"}))
    assert _result(decision) == "ASK"
    assert "/home/user/.ssh/id_rsa" in str(decision["reason"])


def test_ask_on_os_tools_still_allows_an_unrelated_tool() -> None:
    assert _result(ask_on_os_tools(_call("mcp__github__list", {"path": "notes.md"}))) == "ALLOW"


@pytest.mark.parametrize(
    "arguments",
    [{"command": _PATCH}, {"changes": [{"path": "notes.md"}]}],
)
def test_read_only_os_denies_apply_patch(arguments: object) -> None:
    assert _result(read_only_os()(_call("apply_patch", arguments), {})) == "DENY"


def test_read_only_os_denies_acp_write() -> None:
    assert _result(read_only_os()(_call("write_text_file", {"path": "notes.md"}), {})) == "DENY"


def test_read_only_os_still_allows_acp_reads() -> None:
    assert _result(read_only_os()(_call("read_text_file", {"path": "notes.md"}), {})) == "ALLOW"


class _FakeOsEnvironment:
    """The OS environment a delegated read reaches; records each path it serves."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    async def read(self, path: str, *, offset: int, limit: int | None) -> dict[str, object]:
        self.reads.append(path)
        return {"content": "file text\n", "encoding": "utf-8"}


def _acp_executor_with_read_gate(
    executor_cls: type[Any], verdict: str
) -> tuple[Any, _FakeOsEnvironment]:
    """An executor whose TOOL_CALL gate resolves the ASK from ``ask_on_os_tools`` to ``verdict``.

    The server parks an ASK for the human and collapses it to ALLOW or DENY before the
    harness sees it, so the evaluator stands in for the approval card's answer.
    """

    async def evaluate(phase: str, data: dict[str, object]) -> SimpleNamespace:
        if phase != "PHASE_TOOL_CALL":
            return SimpleNamespace(action="POLICY_ACTION_ALLOW")
        assert _result(ask_on_os_tools(_call(str(data["name"]), data["arguments"]))) == "ASK"
        return SimpleNamespace(action=verdict)

    executor = executor_cls(cwd="/work/app")
    env = _FakeOsEnvironment()
    executor._os_environment = env
    executor._policy_evaluator = evaluate
    return executor, env


@pytest.mark.parametrize("executor_cls", [GooseExecutor, QwenExecutor])
def test_acp_read_approved_at_the_ask_is_served(executor_cls: type[Any]) -> None:
    executor, env = _acp_executor_with_read_gate(executor_cls, "POLICY_ACTION_ALLOW")
    assert asyncio.run(executor._handle_fs_read({"path": "notes.md"})) == {
        "content": "file text\n"
    }
    assert env.reads == ["notes.md"]


@pytest.mark.parametrize(
    ("executor_cls", "request_error"),
    [(GooseExecutor, GooseRequestError), (QwenExecutor, QwenRequestError)],
)
def test_acp_read_declined_at_the_ask_is_blocked_before_it_reads(
    executor_cls: type[Any], request_error: type[Exception]
) -> None:
    executor, env = _acp_executor_with_read_gate(executor_cls, "POLICY_ACTION_DENY")
    with pytest.raises(request_error, match="blocked by policy"):
        asyncio.run(executor._handle_fs_read({"path": "notes.md"}))
    assert env.reads == []
    completions = [e for e in executor._fs_events if isinstance(e, ToolCallComplete)]
    assert [c.status for c in completions] == [ToolCallStatus.BLOCKED]


def test_worktree_guard_checks_every_apply_patch_target() -> None:
    guard = worktree_guard()
    assert _result(guard(_call("apply_patch", {"command": _PATCH}), {})) == "DENY"
    assert (
        _result(guard(_call("apply_patch", {"changes": [{"path": "/etc/passwd"}]}), {})) == "DENY"
    )
    assert (
        _result(guard(_call("apply_patch", {"command": "*** Update File: src/app.py\n"}), {}))
        == "ALLOW"
    )


@pytest.mark.parametrize(
    ("patch", "escaping"),
    [
        ("*** Delete File: src/app.py\n  *** Add File: ../../x\n+x\n", "../../x"),
        ("*** Update File: src/app.py\r\n\t*** Add File: /etc/x\r\n+x\r\n", "/etc/x"),
        # Codex keeps U+2028 inside the name, so "ok.txt " is a directory and ".." climbs out.
        (
            "*** Update File: src/app.py\n*** Add File: ok.txt /../../../etc/x\n+x\n",
            "ok.txt /../../../etc/x",
        ),
    ],
)
def test_worktree_guard_reads_headers_the_way_codex_parses_them(patch: str, escaping: str) -> None:
    patch = f"*** Begin Patch\n{patch}*** End Patch\n"
    assert apply_patch_targets({"command": patch}) == ["src/app.py", escaping]
    assert apply_patch_targets(patch) == ["src/app.py", escaping]
    assert _result(worktree_guard()(_call("apply_patch", {"command": patch}), {})) == "DENY"
    # The card shows the repr of its file list, which escapes U+2028.
    assert repr(escaping)[1:-1] in str(
        ask_on_os_tools(_call("apply_patch", {"command": patch}))["reason"]
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"changes": [{"path": "src/a.py", "kind": {"update": {"move_path": "../b.py"}}}]},
        {"changes": {"src/a.py": {"update": {"unified_diff": "", "move_path": "../b.py"}}}},
        {"changes": {"src/a.py": {"type": "update", "movePath": "../b.py"}}},
    ],
)
def test_worktree_guard_checks_tagged_move_destinations(arguments: dict[str, object]) -> None:
    assert apply_patch_targets(arguments) == ["src/a.py", "../b.py"]
    assert _result(worktree_guard()(_call("apply_patch", arguments), {})) == "DENY"


def test_worktree_guard_denies_an_apply_patch_with_no_readable_target() -> None:
    assert _result(worktree_guard()(_call("apply_patch", {"command": "rm -rf ."}), {})) == "DENY"


def test_worktree_guard_allows_acp_reads_outside_the_worktree() -> None:
    guard = worktree_guard()
    assert _result(guard(_call("read_text_file", {"path": "/etc/passwd"}), {})) == "ALLOW"
    assert _result(guard(_call("read_text_file", {"path": "../outside.txt"}), {})) == "ALLOW"


def test_worktree_guard_confines_acp_writes() -> None:
    guard = worktree_guard()
    assert _result(guard(_call("write_text_file", {"path": "/home/user/.bashrc"}), {})) == "DENY"
    assert _result(guard(_call("write_text_file", {"path": "src/notes.md"}), {})) == "ALLOW"


@pytest.mark.parametrize(
    "body",
    [
        # Update-hunk context, removed and added lines are file content, even when
        # they read like a header once stripped.
        (
            "*** Update File: src/app.py\n@@\n *** Update File: /etc/hosts\n"
            "-*** Delete File: /x\n+b\n"
        ),
        "*** Update File: src/app.py\n@@\n  *** Move to: /etc/hosts\n-a\n+b\n",
        "*** Add File: src/new.py\n+*** Add File: /etc/hosts\n+x\n",
    ],
)
def test_header_text_inside_a_hunk_body_is_not_a_target(body: str) -> None:
    patch = f"*** Begin Patch\n{body}*** End Patch\n"
    targets = apply_patch_targets(patch)
    assert targets in (["src/app.py"], ["src/new.py"])
    assert _result(worktree_guard()(_call("apply_patch", patch), {})) == "ALLOW"


def test_a_move_line_right_after_the_update_header_is_read_even_indented() -> None:
    patch = "*** Update File: src/a.py\n  *** Move to: ../b.py\n@@\n-a\n+b\n"
    assert apply_patch_targets(patch) == ["src/a.py", "../b.py"]


def test_a_header_after_an_update_hunk_body_is_still_read() -> None:
    patch = (
        "*** Begin Patch\n*** Update File: a.py\n@@\n-a\n+b\n*** Add File: /etc/x\n"
        "+x\n*** End Patch"
    )
    assert apply_patch_targets(patch) == ["a.py", "/etc/x"]
    assert _result(worktree_guard()(_call("apply_patch", patch), {})) == "DENY"


_CWD = "/work/.worktrees/w1"


def test_codex_pre_tool_use_payload_with_absolute_paths_in_its_cwd() -> None:
    # The shape Codex's PreToolUse hook sends for its freeform apply_patch tool.
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "s1",
        "cwd": _CWD,
        "tool_name": "apply_patch",
        "tool_input": {
            "command": (
                "*** Begin Patch\n"
                f"*** Update File: {_CWD}/src/app.py\n@@\n-a\n+b\n"
                f"*** Add File: {_CWD}/docs/new.md\n+hello\n"
                "*** End Patch\n"
            )
        },
    }
    request = hook_payload_to_evaluation_request("PreToolUse", payload)
    assert request is not None
    data = request["event"]["data"]
    assert data["cwd"] == _CWD
    event = {"type": "tool_call", "data": data}
    assert _result(worktree_guard()(event, {})) == "ALLOW"
    escaping = dict(payload, tool_input={"command": "*** Add File: /work/.worktrees/w2/x\n+x\n"})
    request = hook_payload_to_evaluation_request("PreToolUse", escaping)
    assert request is not None
    assert (
        _result(worktree_guard()({"type": "tool_call", "data": request["event"]["data"]}, {}))
        == "DENY"
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("apply_patch", f"*** Add File: {_CWD}/a.py\n+x\n"),
        ("apply_patch", {"changes": [{"path": f"{_CWD}/a.py", "kind": {"type": "add"}}]}),
        ("write_text_file", {"path": f"{_CWD}/src/notes.md"}),
    ],
)
def test_worktree_guard_places_absolute_paths_inside_the_session_cwd(
    name: str, arguments: object
) -> None:
    guard = worktree_guard()
    assert _result(guard(_call(name, arguments, cwd=_CWD), {})) == "ALLOW"
    assert _result(guard(_call(name, arguments), {})) == "DENY"


@pytest.mark.parametrize(
    ("path", "cwd"),
    [
        ("/work/.worktrees/w1-other/a.py", _CWD),
        (f"{_CWD}/../w2/a.py", _CWD),
        (_CWD, _CWD),
        ("/etc/passwd", "/"),
        ("/work/a.py", "relative/dir"),
    ],
)
def test_worktree_guard_still_denies_paths_outside_the_cwd(path: str, cwd: str) -> None:
    assert (
        _result(worktree_guard()(_call("write_text_file", {"path": path}, cwd=cwd), {})) == "DENY"
    )


def test_claude_hook_cwd_does_not_place_absolute_paths() -> None:
    # Claude's hook cwd follows a cd in Bash, so it never vouches for a path.
    event = _call("Write", {"file_path": f"{_CWD}/a.py"}, cwd=_CWD)
    assert _result(worktree_guard()(event, {})) == "DENY"


def _through_the_server(request: dict[str, object]) -> dict[str, object]:
    """The event worktree_guard sees once POST /policies/evaluate has built its context."""
    event = request["event"]
    assert isinstance(event, dict)
    ctx = _build_evaluation_context(Phase.TOOL_CALL, event["data"], event)
    return dict(_build_event(ctx))


def test_codex_hook_cwd_and_patch_text_survive_the_policy_route() -> None:
    patch = f"*** Begin Patch\n*** Add File: {_CWD}/a.py\n+x\n*** End Patch\n"
    payload = {"hook_event_name": "PreToolUse", "cwd": _CWD, "tool_name": "apply_patch"}
    for tool_input in ({"command": patch}, patch):
        request = hook_payload_to_evaluation_request(
            "PreToolUse", {**payload, "tool_input": tool_input}
        )
        assert request is not None
        event = _through_the_server(request)
        assert _result(worktree_guard()(event, {})) == "ALLOW"
        assert f"{_CWD}/a.py" in str(ask_on_os_tools(event)["reason"])
    outside = "*** Add File: /work/.worktrees/w2/a.py\n+x\n"
    request = hook_payload_to_evaluation_request("PreToolUse", {**payload, "tool_input": outside})
    assert request is not None
    assert _result(worktree_guard()(_through_the_server(request), {})) == "DENY"


@pytest.mark.parametrize("shape", ["command", "changes"])
def test_large_json_patch_arguments_survive_the_policy_route(shape: str) -> None:
    content = "x" * (64 * 1024 + 1)
    arguments = (
        {"command": f"*** Begin Patch\n*** Add File: {_CWD}/a.py\n+{content}\n*** End Patch\n"}
        if shape == "command"
        else {"changes": [{"path": f"{_CWD}/a.py", "content": content}]}
    )
    encoded = json.dumps(arguments)
    assert len(encoded) > 64 * 1024
    # The Codex hook receives the tool input as the JSON string it was encoded into.
    payload = {"hook_event_name": "PreToolUse", "cwd": _CWD, "tool_name": "apply_patch"}
    request = hook_payload_to_evaluation_request("PreToolUse", {**payload, "tool_input": encoded})
    assert request is not None
    event = _through_the_server(request)
    assert event["data"]["arguments"] == arguments
    assert _result(worktree_guard()(event, {})) == "ALLOW"


def test_acp_write_cwd_survives_the_policy_route() -> None:
    # The data the goose/qwen fs gate hands the runner, which posts it unchanged.
    request = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "data": {
                "name": "write_text_file",
                "arguments": {"path": f"{_CWD}/notes.md"},
                "cwd": _CWD,
            },
        }
    }
    assert _result(worktree_guard()(_through_the_server(request), {})) == "ALLOW"


def test_a_tool_call_without_a_cwd_falls_back_to_the_session_workspace() -> None:
    from omnigent.server.routes.sessions.routes_hooks import default_tool_call_cwd

    # What an older runner wheel posts for an ACP write: no cwd.
    request = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "data": {"name": "write_text_file", "arguments": {"path": f"{_CWD}/notes.md"}},
        }
    }
    event = request["event"]
    ctx = _build_evaluation_context(Phase.TOOL_CALL, event["data"], event)
    denied = worktree_guard()(dict(_build_event(ctx)), {})
    assert _result(denied) == "DENY"
    assert "no session cwd was forwarded" in str(denied["reason"])
    default_tool_call_cwd(ctx, _CWD)
    assert _result(worktree_guard()(dict(_build_event(ctx)), {})) == "ALLOW"
    # A forwarded cwd is never replaced by the workspace.
    forwarded = _build_evaluation_context(
        Phase.TOOL_CALL, {**event["data"], "cwd": "/elsewhere"}, event
    )
    default_tool_call_cwd(forwarded, _CWD)
    assert forwarded.content["cwd"] == "/elsewhere"


@pytest.mark.parametrize(
    ("path", "cwd", "expected"),
    [
        ("C:\\work\\w1\\src\\a.py", "C:\\work\\w1", "ALLOW"),
        ("c:/work/w1/a.py", "C:\\Work\\W1", "ALLOW"),
        ("C:\\work\\w2\\a.py", "C:\\work\\w1", "DENY"),
        ("C:\\work\\w1\\..\\w2\\a.py", "C:\\work\\w1", "DENY"),
        ("C:\\Windows\\a.dll", "C:\\", "DENY"),
        ("D:\\work\\w1\\a.py", "C:\\work\\w1", "DENY"),
    ],
)
def test_windows_paths_are_placed_against_a_windows_cwd(
    path: str, cwd: str, expected: str
) -> None:
    event = _call("write_text_file", {"path": path}, cwd=cwd)
    assert _result(worktree_guard()(event, {})) == expected


def test_the_workspace_fallback_touches_only_apply_patch_and_acp_writes() -> None:
    from omnigent.server.routes.sessions.routes_hooks import (
        default_tool_call_cwd,
        needs_default_cwd,
    )

    for name, arguments in (("Bash", {"command": "ls"}), ("Write", {"file_path": "/x"})):
        event = {"type": "PHASE_TOOL_CALL", "data": {"name": name, "arguments": arguments}}
        ctx = _build_evaluation_context(Phase.TOOL_CALL, event["data"], event)
        assert not needs_default_cwd(ctx)
        default_tool_call_cwd(ctx, _CWD)
        assert "cwd" not in ctx.content


@pytest.mark.parametrize(
    ("name", "arguments"),
    [("Bash", {"command": "ls"}), ("read_text_file", {"path": "a"}), ("mcp__github__list", {})],
)
def test_a_forwarded_cwd_reaches_only_the_write_tools(name: str, arguments: object) -> None:
    event = {
        "type": "PHASE_TOOL_CALL",
        "data": {"name": name, "arguments": arguments, "cwd": _CWD},
    }
    ctx = _build_evaluation_context(Phase.TOOL_CALL, event["data"], event)
    assert "cwd" not in ctx.content
    write = {
        "type": "PHASE_TOOL_CALL",
        "data": {"name": "write_text_file", "arguments": {}, "cwd": _CWD},
    }
    assert _build_evaluation_context(Phase.TOOL_CALL, write["data"], write).content["cwd"] == _CWD


@pytest.mark.parametrize("harness", ["qwen", "goose"])
def test_an_acp_write_is_gated_with_the_session_cwd_and_a_read_without(harness: str) -> None:
    import asyncio
    from types import SimpleNamespace
    from typing import Any, cast

    from omnigent.inner.goose_executor import GooseExecutor
    from omnigent.inner.qwen_executor import QwenExecutor

    os_env = cast(Any, SimpleNamespace(sandbox=SimpleNamespace(type="none")))
    executor: Any = (
        QwenExecutor(cwd=_CWD, os_env=os_env, qwen_path="/opt/qwen/bin/qwen")
        if harness == "qwen"
        else GooseExecutor(cwd=_CWD, os_env=os_env, goose_path="/opt/goose/goose")
    )
    seen: list[dict[str, object]] = []

    async def evaluator(phase: str, data: dict[str, object]) -> object:
        seen.append(data)
        event = {"type": "tool_call", "data": data}
        decision = worktree_guard()(event, {})
        action = "POLICY_ACTION_DENY" if _result(decision) == "DENY" else "POLICY_ACTION_ALLOW"
        return SimpleNamespace(action=action)

    executor._policy_evaluator = evaluator
    inside = {"path": f"{_CWD}/notes.md", "content": "x"}
    outside = {"path": "/etc/hosts", "content": "x"}
    assert asyncio.run(executor._fs_call_policy_denies("write_text_file", inside)) is False
    assert asyncio.run(executor._fs_call_policy_denies("write_text_file", outside)) is True
    assert seen[0]["cwd"] == _CWD
    asyncio.run(executor._fs_call_policy_denies("read_text_file", {"path": "a.txt"}))
    assert "cwd" not in seen[-1]


def test_worktree_guard_checks_every_normalized_acp_target() -> None:
    # The executor puts every filesystem target of an ACP edit into ``paths``;
    # one escaping target denies the whole call.
    guard = worktree_guard()
    call = _call("sys_os_edit", {"path": "src/a.py", "paths": ["src/a.py", "/etc/hosts"]})
    assert _result(guard(call, {})) == "DENY"
    in_tree = _call("sys_os_edit", {"path": "src/a.py", "paths": ["src/a.py", "src/b.py"]})
    assert _result(guard(in_tree, {})) == "ALLOW"
