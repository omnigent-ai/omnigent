"""A tool call naming several paths is checked against path policies for every path.

The policy engine fans the call out per path (read-only), then evaluates the call
once, so per-call counters, approval cards and latency are not multiplied.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from omnigent.db.utils import clear_engine_cache
from omnigent.policies.function import FunctionPolicy
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.engine import PolicyEngine, _per_path_contexts
from omnigent.spec.types import FunctionPolicySpec, Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class _PathPolicy:
    """Allows ``notes/``, asks for ``drafts/``, denies the rest; counts calls in session state."""

    def __init__(self) -> None:
        self.seen: list[tuple[object, object]] = []
        self.llm_clients: list[object] = []
        self.metadata: list[object] = []
        self.path_passes: list[object] = []

    def __call__(self, event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        arguments = event["data"]["arguments"]
        path, paths = arguments.get("path"), arguments.get("paths")
        self.seen.append((path, paths))
        self.llm_clients.append(event.get("llm_client"))
        self.metadata.append(arguments.get("metadata"))
        self.path_passes.append((event.get("context") or {}).get("path_pass"))
        counter = [{"key": "edits", "action": "increment", "value": 1}]
        if isinstance(path, str) and path.startswith("notes/"):
            return {"result": "ALLOW", "state_updates": counter}
        if isinstance(path, str) and path.startswith("drafts/"):
            return {"result": "ASK", "reason": f"edit {path}?", "state_updates": counter}
        return {"result": "DENY", "reason": f"no edits to {path}", "state_updates": counter}


_LLM = object()


def _engine(policy: _PathPolicy, tmp_path: Path) -> PolicyEngine:
    conversations = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'engine.db'}")
    conversation = conversations.create_conversation()
    return PolicyEngine(
        policies=[FunctionPolicy(FunctionPolicySpec(name="paths", on=None), policy)],
        label_defs={},
        ask_timeout=60,
        conversation_id=conversation.id,
        initial_labels={},
        conversation_store=conversations,
        llm_client=_LLM,
    )


def _edit(*paths: str) -> EvaluationContext:
    # What the forwarder sends for a multi-file edit: the first path, then all of them.
    arguments: dict[str, object] = {"path": paths[0]}
    if len(paths) > 1:
        arguments["paths"] = list(paths)
    return EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "edit", "arguments": arguments},
        tool_name="edit",
    )


def _run(policy: _PathPolicy, ctx: EvaluationContext, tmp_path: Path) -> tuple[Any, PolicyEngine]:
    engine = _engine(policy, tmp_path)
    try:
        result = asyncio.run(engine.evaluate(ctx))
    finally:
        clear_engine_cache()
    return result, engine


def _evaluate(
    policy: _PathPolicy, ctx: EvaluationContext, tmp_path: Path
) -> tuple[PolicyAction, PolicyEngine]:
    result, engine = _run(policy, ctx, tmp_path)
    return result.action, engine


def test_a_denied_second_file_denies_the_whole_call(tmp_path: Path) -> None:
    # The reported ordering: the allowed file first, the denied one second.
    policy = _PathPolicy()
    action, _ = _evaluate(policy, _edit("notes/setup.txt", "/home/dev/.bashrc"), tmp_path)
    assert action == PolicyAction.DENY
    assert ("/home/dev/.bashrc", ["/home/dev/.bashrc"]) in policy.seen


def test_allowed_paths_apply_the_call_state_once(tmp_path: Path) -> None:
    policy = _PathPolicy()
    action, engine = _evaluate(
        policy, _edit("notes/a.txt", "notes/b.txt", "notes/c.txt"), tmp_path
    )
    assert action == PolicyAction.ALLOW
    # Each path was checked, and the call itself was evaluated with its full paths list.
    assert [seen[0] for seen in policy.seen] == [
        "notes/a.txt",
        "notes/b.txt",
        "notes/c.txt",
        "notes/a.txt",
    ]
    assert policy.seen[-1][1] == ["notes/a.txt", "notes/b.txt", "notes/c.txt"]
    # The per-call counter moved once, not once per path.
    assert engine.session_state.get("edits") == 1


def test_an_asked_path_asks_once_naming_every_path_that_needs_approval(tmp_path: Path) -> None:
    policy = _PathPolicy()
    result, engine = _run(policy, _edit("notes/a.txt", "drafts/b.txt", "drafts/c.txt"), tmp_path)
    assert result.action == PolicyAction.ASK
    # One card for the call, naming each asking path once.
    assert result.reason.count("drafts/b.txt") == 1 and result.reason.count("drafts/c.txt") == 1
    assert "Paths needing approval: drafts/b.txt, drafts/c.txt" in result.reason
    # Nothing commits before the approval; the call's own state rides on the ASK.
    assert engine.session_state.get("edits") is None
    assert result.state_updates and len(result.state_updates) == 1


def test_a_single_path_call_is_evaluated_once_as_sent(tmp_path: Path) -> None:
    policy = _PathPolicy()
    action, engine = _evaluate(policy, _edit("notes/a.txt"), tmp_path)
    assert action == PolicyAction.ALLOW
    assert policy.seen == [("notes/a.txt", None)]
    assert engine.session_state.get("edits") == 1


@pytest.mark.parametrize("paths", [["notes/a.txt", "notes/a.txt"], ["notes/a.txt", ""]])
def test_duplicate_or_empty_paths_do_not_fan_out(paths: list[str], tmp_path: Path) -> None:
    policy = _PathPolicy()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "edit", "arguments": {"path": paths[0], "paths": paths}},
        tool_name="edit",
    )
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.ALLOW
    assert len(policy.seen) == 1


def test_a_denied_multi_path_call_still_counts_once(tmp_path: Path) -> None:
    policy = _PathPolicy()
    action, engine = _evaluate(policy, _edit("notes/a.txt", "/etc/passwd"), tmp_path)
    assert action == PolicyAction.DENY
    assert engine.session_state.get("edits") == 1


def test_per_path_passes_run_no_llm_classifier_and_keep_metadata(tmp_path: Path) -> None:
    policy = _PathPolicy()
    ctx = _edit("notes/a.txt", "notes/b.txt")
    assert isinstance(ctx.content, dict)
    ctx.content["arguments"]["metadata"] = {"diff": "..."}
    _evaluate(policy, ctx, tmp_path)
    # Two read-only path passes without the client, then the call with it; metadata stays,
    # so a policy that indexes it does not fail closed on a path pass.
    assert policy.llm_clients == [None, None, _LLM]
    assert policy.metadata == [{"diff": "..."}] * 3


def test_a_single_file_diff_header_pair_is_not_fanned_out(tmp_path: Path) -> None:
    policy = _PathPolicy()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={
            "name": "sys_os_edit",
            "arguments": {
                "path": "notes/x.txt",
                "paths": ["a/notes/x.txt", "b/notes/x.txt"],
                "diff": "--- a/notes/x.txt\n+++ b/notes/x.txt\n@@ -1 +1 @@\n-old\n+new\n",
            },
        },
        tool_name="sys_os_edit",
    )
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.ALLOW
    assert len(policy.seen) == 1


@pytest.mark.parametrize(
    ("paths", "diff"),
    [
        (
            ["notes/new.txt", "b/notes/new.txt"],
            "--- /dev/null\n+++ b/notes/new.txt\n@@ -0,0 +1 @@\n+new\n",
        ),
        (
            ["a/notes/old.txt", "notes/old.txt"],
            "--- a/notes/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n",
        ),
    ],
    ids=["add", "delete"],
)
def test_an_add_or_delete_diff_header_is_not_fanned_out(
    paths: list[str], diff: str, tmp_path: Path
) -> None:
    policy = _PathPolicy()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        # The call's own path is the file; the header names ride in paths.
        content={
            "name": "sys_os_edit",
            "arguments": {"path": paths[0].removeprefix("a/"), "paths": paths, "diff": diff},
        },
        tool_name="sys_os_edit",
    )
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.ALLOW
    assert len(policy.seen) == 1


def test_each_path_pass_gets_only_its_own_file_metadata(tmp_path: Path) -> None:
    policy = _PathPolicy()
    ctx = _edit("notes/a.txt", "notes/b.txt")
    assert isinstance(ctx.content, dict)
    ctx.content["arguments"]["metadata"] = {
        "diff": "whole patch",
        "files": [
            {"filePath": "/work/notes/a.txt", "patch": "patch a"},
            {"filePath": "/work/notes/b.txt", "patch": "patch b"},
        ],
    }
    _evaluate(policy, ctx, tmp_path)
    first, second, call = (cast(dict[str, Any], seen) for seen in policy.metadata)
    assert first == {
        "diff": "patch a",
        "files": [{"filePath": "/work/notes/a.txt", "patch": "patch a"}],
    }
    assert second == {
        "diff": "patch b",
        "files": [{"filePath": "/work/notes/b.txt", "patch": "patch b"}],
    }
    assert call["diff"] == "whole patch" and len(call["files"]) == 2


class _WholeCallLimit(_PathPolicy):
    """Asks for drafts/, and denies any call that names more than two files."""

    def __call__(self, event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        paths = event["data"]["arguments"].get("paths") or []
        if len(paths) > 2:
            self.seen.append((event["data"]["arguments"].get("path"), paths))
            self.llm_clients.append(event.get("llm_client"))
            return {
                "result": "DENY",
                "reason": "too many files",
                "state_updates": [{"key": "edits", "action": "increment", "value": 1}],
            }
        return super().__call__(event, config)


def test_a_whole_call_denial_while_a_path_asks_still_counts(tmp_path: Path) -> None:
    policy = _WholeCallLimit()
    action, engine = _evaluate(
        policy, _edit("drafts/a.txt", "drafts/b.txt", "drafts/c.txt"), tmp_path
    )
    assert action == PolicyAction.DENY
    assert engine.session_state.get("edits") == 1
    # Three path passes and one call pass: the denial is committed, not evaluated again,
    # so the classifier sees the call once.
    assert len(policy.seen) == 4
    assert policy.llm_clients == [None, None, None, _LLM]


def test_the_native_popup_copy_is_capped_and_points_to_the_full_list() -> None:
    from omnigent.server.routes._sessions.orchestration import _POPUP_MESSAGE_LIMIT, _popup_message

    paths = ", ".join(f"src/module_{index}/file_{index}.py" for index in range(400))
    message = f"Paths needing approval: {paths}"
    capped = _popup_message(message)
    assert len(capped) < _POPUP_MESSAGE_LIMIT + 100
    assert capped.endswith("(the full list is on the approval card in the session)")
    shown = capped.count("file_")
    assert f"and {400 - shown} more" in capped
    assert _popup_message("short") == "short"
    # Only the paths line is capped: a long command under Require Approval keeps its full text.
    long_command = "Run: " + "x" * 6000 + "\nApprove?"
    assert _popup_message(long_command) == long_command
    asked = f"prompt: review this edit\n{message}"
    assert _popup_message(asked).startswith("prompt: review this edit\nPaths needing approval: ")


class _SeparatorPolicy(_PathPolicy):
    """Allows only backslash paths, as written: a rule for the form a Windows caller sends."""

    def __call__(self, event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        arguments = event["data"]["arguments"]
        path = arguments.get("path")
        self.seen.append((path, arguments.get("paths")))
        self.llm_clients.append(event.get("llm_client"))
        self.metadata.append(arguments.get("metadata"))
        self.path_passes.append((event.get("context") or {}).get("path_pass"))
        if isinstance(path, str) and path.startswith("notes\\"):
            return {
                "result": "ALLOW",
                "state_updates": [{"key": "edits", "action": "increment", "value": 1}],
            }
        return {"result": "DENY", "reason": f"no edits to {path}"}


def test_a_windows_style_multi_file_call_is_allowed_as_sent(
    tmp_path: Path,
) -> None:
    # The call a rule allows, evaluated with its paths as sent: a path pass that rewrote the
    # separators would show the policy "notes/a.txt" and deny a call the rule allows.
    policy = _SeparatorPolicy()
    action, engine = _evaluate(policy, _edit("notes\\a.txt", "notes\\b.txt"), tmp_path)
    assert action == PolicyAction.ALLOW
    assert [path for path, _ in policy.seen] == ["notes\\a.txt", "notes\\b.txt", "notes\\a.txt"]
    assert policy.seen[-1][1] == ["notes\\a.txt", "notes\\b.txt"]
    assert engine.session_state.get("edits") == 1


@pytest.mark.parametrize(
    "paths",
    [["notes\\a.txt", "notes/a.txt"], ["notes/a.txt", "notes\\a.txt"]],
    ids=["backslash-first", "slash-first"],
)
def test_a_backslash_and_a_slash_spelling_are_two_targets_each_checked_as_sent(
    paths: list[str], tmp_path: Path
) -> None:
    # On POSIX a backslash is a filename character, so the two spellings can be two files.
    policy = _SeparatorPolicy()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "edit", "arguments": {"path": paths[0], "paths": paths}},
        tool_name="edit",
    )
    # One pass per spelling, each with its path as sent.
    assert [_context_arguments(path_ctx)["paths"] for path_ctx in _per_path_contexts(ctx)] == [
        [path] for path in paths
    ]
    result_action, _ = _evaluate(policy, ctx, tmp_path)
    # The rule denies the slash spelling, whichever comes first.
    assert result_action == PolicyAction.DENY
    assert ("notes/a.txt", ["notes/a.txt"]) in policy.seen


def _context_arguments(ctx: EvaluationContext) -> dict[str, Any]:
    assert isinstance(ctx.content, dict)
    return cast(dict[str, Any], ctx.content["arguments"])


class _SecretsRule(_PathPolicy):
    """Denies ``secrets/*`` on ``arguments.path`` and allows everything else."""

    def __call__(self, event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        path = event["data"]["arguments"].get("path")
        self.seen.append((path, event["data"]["arguments"].get("paths")))
        if isinstance(path, str) and path.startswith("secrets/"):
            return {"result": "DENY", "reason": f"no edits to {path}"}
        return {"result": "ALLOW"}


def test_a_slash_path_behind_its_backslash_spelling_is_still_denied(tmp_path: Path) -> None:
    policy = _SecretsRule()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={
            "name": "edit",
            "arguments": {"path": "secrets\\k", "paths": ["secrets\\k", "secrets/k"]},
        },
        tool_name="edit",
    )
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.DENY
    assert ("secrets/k", ["secrets/k"]) in policy.seen


def test_a_backslash_prefixed_name_is_not_a_diff_header(tmp_path: Path) -> None:
    # On POSIX ``a\secrets/k`` sits under a directory named ``a\secrets``, not
    # under git's ``a/`` header for ``secrets/k``.
    policy = _SecretsRule()
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={
            "name": "edit",
            "arguments": {"path": "a\\secrets/k", "paths": ["a\\secrets/k", "secrets/k"]},
        },
        tool_name="edit",
    )
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.DENY
    assert ("secrets/k", ["secrets/k"]) in policy.seen


_SECRETS_HEADER_DIFF = "--- a/secrets/key\n+++ b/secrets/key\n@@ -1 +1 @@\n-old\n+new\n"


def _header_named_edit(**diff_arguments: object) -> EvaluationContext:
    return EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={
            "name": "sys_os_edit",
            "arguments": {
                "path": "a/secrets/key",
                "paths": ["a/secrets/key", "secrets/key"],
                **diff_arguments,
            },
        },
        tool_name="sys_os_edit",
    )


@pytest.mark.parametrize(
    "diff_arguments",
    [
        {},
        {
            "diff": (
                "--- notes/x.txt\n+++ notes/x.txt\n@@ -1,2 +1,2 @@\n"
                "--- a/secrets/key\n+++ b/secrets/key\n keep\n"
            )
        },
        {"diff": "--- secrets/key\n+++ secrets/key\n@@ -1 +1 @@\n-old\n+new\n"},
    ],
    ids=["no-diff", "header-only-inside-a-hunk", "unprefixed-header"],
)
def test_an_a_prefixed_name_without_its_diff_header_gets_its_own_pass(
    diff_arguments: dict[str, object], tmp_path: Path
) -> None:
    # Without a real ``--- a/secrets/key`` header, ``a/secrets/key`` may be a file under ``a/``.
    policy = _SecretsRule()
    ctx = _header_named_edit(**diff_arguments)
    assert [_context_arguments(path_ctx)["path"] for path_ctx in _per_path_contexts(ctx)] == [
        "a/secrets/key",
        "secrets/key",
    ]
    action, _ = _evaluate(policy, ctx, tmp_path)
    assert action == PolicyAction.DENY
    assert ("secrets/key", ["secrets/key"]) in policy.seen


@pytest.mark.parametrize(
    "diff_arguments",
    [{"diff": _SECRETS_HEADER_DIFF}, {"metadata": {"diff": _SECRETS_HEADER_DIFF}}],
    ids=["diff-argument", "metadata-diff"],
)
def test_an_a_prefixed_name_with_its_diff_header_is_folded_into_one_target(
    diff_arguments: dict[str, object], tmp_path: Path
) -> None:
    policy = _SecretsRule()
    ctx = _header_named_edit(**diff_arguments)
    assert _per_path_contexts(ctx) == []
    _evaluate(policy, ctx, tmp_path)
    assert policy.seen == [("a/secrets/key", ["a/secrets/key", "secrets/key"])]


def test_path_passes_are_marked_and_see_the_path_as_sent(tmp_path: Path) -> None:
    # A whole-call rule can skip path passes.
    policy = _SeparatorPolicy()
    _evaluate(policy, _edit("notes\\a.txt", "notes\\b.txt"), tmp_path)
    assert policy.path_passes == [True, True, False]
    assert [path for path, _ in policy.seen] == ["notes\\a.txt", "notes\\b.txt", "notes\\a.txt"]


def test_metadata_matches_a_backslash_filepath_to_its_call_path(tmp_path: Path) -> None:
    policy = _SeparatorPolicy()
    ctx = _edit("notes\\a.txt", "notes\\b.txt")
    assert isinstance(ctx.content, dict)
    ctx.content["arguments"]["metadata"] = {
        "diff": "whole patch",
        "files": [
            {"filePath": "C:\\work\\notes\\a.txt", "patch": "patch a"},
            {"filePath": "C:\\work\\notes\\b.txt", "patch": "patch b"},
        ],
    }
    _evaluate(policy, ctx, tmp_path)
    first, second, _call = (cast(dict[str, Any], seen) for seen in policy.metadata)
    assert [entry["patch"] for entry in first["files"]] == ["patch a"]
    assert [entry["patch"] for entry in second["files"]] == ["patch b"]


def test_intent_policy_warns_about_a_missing_client_only_outside_path_passes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.policies.builtins.routing import intent_based_authorization

    evaluate = cast(Any, intent_based_authorization())
    event = {
        "type": "tool_call",
        "target": "edit",
        "data": {"arguments": {"path": "a"}},
        "session_state": {"_intent_based_authorization_intent": "fix a bug"},
    }
    with caplog.at_level("WARNING"):
        assert (
            asyncio.run(
                evaluate(cast(Any, {**event, "llm_client": None, "context": {"path_pass": True}}))
            )
            is None
        )
        assert "no llm_client" not in caplog.text
        assert (
            asyncio.run(
                evaluate(cast(Any, {**event, "llm_client": None, "context": {"path_pass": False}}))
            )
            is None
        )
        assert "no llm_client" in caplog.text


def test_prompt_policy_warns_about_a_missing_client_only_outside_path_passes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.policies.builtins.prompt import prompt_policy

    evaluate = cast(Any, prompt_policy(prompt="Deny edits to secrets."))
    with caplog.at_level("WARNING"):
        assert (
            asyncio.run(evaluate(cast(Any, {"llm_client": None, "context": {"path_pass": True}})))
            is None
        )
        assert "no llm: config" not in caplog.text
        assert (
            asyncio.run(evaluate(cast(Any, {"llm_client": None, "context": {"path_pass": False}})))
            is None
        )
        assert "no llm: config" in caplog.text
