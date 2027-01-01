"""Tests for the runner's claude-native base-args assembly.

``_build_claude_native_base_args`` is the pure seam that turns a
session's persisted launch config (reasoning_effort, model_override,
terminal_launch_args) into the base ``claude`` CLI args a
daemon/server-spawned runner launches with — before
``augment_claude_args`` layers on the bridge/MCP/hook/AP wiring. The
invariants under test (order, model precedence, ignore-unknown-effort)
are what make a host-spawned launch match what the CLI would have
passed. See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.claude_native.bridge import (
    _CLAUDE_HOOK_ENV_PINS,
    claude_launch_permission_mode,
)
from omnigent.harnesses.claude_native.main import (
    ClaudeNativeUcodeConfig,
    build_native_claude_terminal_env,
)
from omnigent.runner.app import _build_claude_native_base_args, _claude_terminal_env_unset
from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS
from omnigent.runner.native.orchestration import (
    _ROUTED_SPAWN_ALLOWED_TOOLS,
    _claude_launch_metadata_from_envelope,
    _load_claude_launch_metadata,
    _load_legacy_claude_launch_metadata,
    _routed_spawn_launch_args,
)
from omnigent.runner.subagent_routing import AUTO_HARNESS_LABEL_KEY


@pytest.mark.parametrize(
    ("reasoning_effort", "model_override", "terminal_launch_args", "expected"),
    [
        # Effort only → "--effort <value>"; nothing else contributed.
        ("high", None, None, ("--effort", "high")),
        # Pass-through flags are included verbatim; model_override is
        # appended as a default --model because the user gave no --model.
        (
            None,
            "claude-opus-4-7",
            ["--dangerously-skip-permissions"],
            ("--dangerously-skip-permissions", "--model", "claude-opus-4-7"),
        ),
        # Explicit --model in pass-through args WINS over model_override
        # (space form): the override default must not be appended.
        (None, "claude-opus-4-7", ["--model", "sonnet"], ("--model", "sonnet")),
        # Explicit --model in pass-through args WINS (joined form): the
        # ``--model=X`` spelling must also suppress the override default.
        (None, "claude-opus-4-7", ["--model=sonnet"], ("--model=sonnet",)),
        # A pass-through --effort (either form) is the one Claude runs at,
        # so the persisted effort must not add a second, conflicting flag.
        ("high", None, ["--effort", "xhigh"], ("--effort", "xhigh")),
        ("high", None, ["--verbose", "--effort=max"], ("--verbose", "--effort=max")),
        # Full ordering: effort prefix, then pass-through, then the
        # model default last. A different order would mean the assembly
        # logic changed and the launch command no longer matches the CLI.
        (
            "high",
            "claude-opus-4-7",
            ["--verbose"],
            ("--effort", "high", "--verbose", "--model", "claude-opus-4-7"),
        ),
        # Nothing persisted → no args (Claude uses its settings.json
        # defaults). A non-empty result here would mean we injected a
        # phantom flag.
        (None, None, None, ()),
        # An empty pass-through list behaves like None — contributes
        # nothing, but the model default still applies.
        (None, "claude-opus-4-7", [], ("--model", "claude-opus-4-7")),
        # An unrecognised effort is dropped (not a Claude effort), so it
        # never reaches the CLI as a bogus ``--effort`` value.
        ("bogus-effort", None, None, ()),
        # Older clients put the prompt first; fresh launches still accept it
        # ahead of variadic flag values and the model default.
        (
            None,
            "claude-opus-4-7",
            ["hello", "--mcp-config", "mcp.json"],
            ("hello", "--mcp-config", "mcp.json", "--model", "claude-opus-4-7"),
        ),
        # Codex's "Ask for approval" selectors make Claude exit at startup.
        (
            None,
            None,
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="user"',
                "--verbose",
            ],
            ("--verbose",),
        ),
        (
            None,
            None,
            ["--sandbox", "read-only", "--", "--sandbox=read-only"],
            ("--", "--sandbox=read-only"),
        ),
        (
            None,
            "default-model",
            ["--system-prompt", "--sandbox=read-only", "--sandbox", "read-only"],
            ("--system-prompt", "--sandbox=read-only", "--model", "default-model"),
        ),
        (
            None,
            None,
            ["--settings", "--sandbox=read-only", "--ask-for-approval=never"],
            ("--settings", "--sandbox=read-only"),
        ),
        (
            None,
            None,
            ["--system-prompt=--sandbox=read-only", "--sandbox=read-only", "--verbose"],
            ("--system-prompt=--sandbox=read-only", "--verbose"),
        ),
        (
            None,
            None,
            ['--settings={"key":"--sandbox=read-only"}', "--config=approval_policy=never"],
            ('--settings={"key":"--sandbox=read-only"}',),
        ),
        (
            None,
            None,
            ["--system-prompt", "--", "--sandbox=read-only", "--", "--sandbox=read-only"],
            ("--system-prompt", "--", "--", "--sandbox=read-only"),
        ),
        (
            None,
            None,
            ["--system-prompt", "--sandbox", "--ask-for-approval", "never"],
            ("--system-prompt", "--sandbox"),
        ),
        (
            None,
            None,
            ["--print", "--workload", "--sandbox=read-only", "--permission-mode", "plan"],
            ("--print", "--workload", "--sandbox=read-only", "--permission-mode", "plan"),
        ),
        (
            None,
            None,
            ["--workload=batch", "--sandbox=read-only", "--permission-mode", "plan"],
            ("--workload=batch", "--permission-mode", "plan"),
        ),
        (
            None,
            None,
            ["--print", "--append-subagent-system-prompt-file", "--sandbox=read-only"],
            ("--print", "--append-subagent-system-prompt-file", "--sandbox=read-only"),
        ),
    ],
    ids=[
        "effort-only",
        "model-default-appended",
        "explicit-model-space-wins",
        "explicit-model-joined-wins",
        "explicit-effort-space-wins",
        "explicit-effort-joined-wins",
        "full-ordering",
        "all-none",
        "empty-passthrough-still-adds-model",
        "unknown-effort-dropped",
        "leading-prompt-stays-first",
        "codex-permission-args-dropped",
        "positional-text-after-terminator-kept",
        "selector-looking-prompt-kept",
        "selector-looking-settings-kept",
        "joined-prompt-kept-selector-dropped",
        "joined-settings-kept-config-dropped",
        "terminator-as-prompt-value",
        "selector-token-as-prompt-value",
        "selector-as-workload-value",
        "joined-workload-followed-by-selector",
        "selector-as-subagent-prompt-file",
    ],
)
def test_build_claude_native_base_args(
    reasoning_effort: str | None,
    model_override: str | None,
    terminal_launch_args: list[str] | None,
    expected: tuple[str, ...],
) -> None:
    """
    Assemble base args from persisted launch config.

    Each case pins one invariant; the expected tuple is the exact arg
    vector the runner must hand to ``augment_claude_args``. A mismatch
    means a daemon/server-spawned claude launch would diverge from the
    CLI's command (wrong order, missing pass-through flag, or the model
    override clobbering an explicit user ``--model``).
    """
    assert (
        _build_claude_native_base_args(
            reasoning_effort=reasoning_effort,
            model_override=model_override,
            terminal_launch_args=terminal_launch_args,
        )
        == expected
    )


@pytest.mark.parametrize(
    (
        "reasoning_effort",
        "model_override",
        "terminal_launch_args",
        "resume",
        "skip_initial_prompt",
        "expected",
    ),
    [
        # Resume alone → just the --resume prefix.
        (None, None, None, "sid-123", False, ("--resume", "sid-123")),
        # --resume comes FIRST, before effort / pass-through / model —
        # mirroring the CLI's (*cold_resume_args, *claude_args) order.
        (
            "high",
            "claude-opus-4-7",
            ["--verbose"],
            "sid-123",
            False,
            ("--resume", "sid-123", "--effort", "high", "--verbose", "--model", "claude-opus-4-7"),
        ),
        # No resume id → no --resume (fresh launch, or no local
        # transcript could be synthesized).
        (None, None, ["--verbose"], None, False, ("--verbose",)),
        (
            None,
            None,
            [
                "old prompt\nsecond line",
                "--permission-mode",
                "auto",
                "--mcp-config",
                "a.json",
                "b.json",
            ],
            "sid-123",
            True,
            (
                "--resume",
                "sid-123",
                "--permission-mode",
                "auto",
                "--mcp-config",
                "a.json",
                "b.json",
            ),
        ),
        (None, None, ["old prompt"], "sid-123", True, ("--resume", "sid-123")),
        # An older client's explicit ``--resume -p`` prompt has not run yet.
        (
            None,
            None,
            ["new prompt", "--verbose"],
            "sid-123",
            False,
            ("--resume", "sid-123", "new prompt", "--verbose"),
        ),
        (
            None,
            None,
            ["old prompt", "--model=sonnet", "--verbose"],
            None,
            True,
            ("--model=sonnet", "--verbose"),
        ),
        (
            None,
            None,
            ["--permission-mode", "auto", "--mcp-config", "a.json", "b.json"],
            "sid-123",
            False,
            (
                "--resume",
                "sid-123",
                "--permission-mode",
                "auto",
                "--mcp-config",
                "a.json",
                "b.json",
            ),
        ),
        (
            None,
            None,
            ["--session-id", "11111111-2222-3333-4444-555555555555", "--verbose"],
            "sid-123",
            False,
            ("--resume", "sid-123", "--verbose"),
        ),
        (
            None,
            None,
            ["--session-id=11111111-2222-3333-4444-555555555555", "--verbose"],
            "sid-123",
            False,
            ("--resume", "sid-123", "--verbose"),
        ),
        (
            None,
            None,
            ["--fork-session", "--session-id", "new-id"],
            "sid-123",
            False,
            ("--resume", "sid-123", "--fork-session", "--session-id", "new-id"),
        ),
        (
            None,
            None,
            ["--session-id", "11111111-2222-3333-4444-555555555555"],
            None,
            False,
            ("--session-id", "11111111-2222-3333-4444-555555555555"),
        ),
    ],
    ids=[
        "resume-only",
        "resume-first-ordering",
        "no-resume",
        "legacy-prompt-omitted",
        "legacy-prompt-only",
        "unconsumed-legacy-prompt-kept-on-resume",
        "legacy-prompt-omitted-without-transcript",
        "flag-values-preserved",
        "resume-drops-session-id",
        "resume-drops-joined-session-id",
        "fork-session-keeps-session-id",
        "fresh-launch-keeps-session-id",
    ],
)
def test_build_claude_native_base_args_resume_prefix(
    reasoning_effort: str | None,
    model_override: str | None,
    terminal_launch_args: list[str] | None,
    resume: str | None,
    skip_initial_prompt: bool,
    expected: tuple[str, ...],
) -> None:
    """
    A cold-resume session id is prepended as ``--resume <sid>`` ahead of
    every other arg.

    The ordering matters: Claude applies ``--resume`` to pick the
    transcript, and the runner-side launch must match the CLI's
    long-standing ``--resume``-first arg vector. A wrong position (or a
    missing prefix when an id is supplied) would mean a daemon/web-UI
    resume silently starts a fresh Claude session instead of reopening
    the prior transcript.
    """
    assert (
        _build_claude_native_base_args(
            reasoning_effort=reasoning_effort,
            model_override=model_override,
            terminal_launch_args=terminal_launch_args,
            resume_external_session_id=resume,
            skip_initial_prompt=skip_initial_prompt,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("terminal_launch_args", "items_status", "pages", "has_prior_history", "expected", "requests"),
    [
        (["--verbose"], 200, [["--verbose"]], True, False, 0),
        (
            ["old prompt\nsecond line", "--verbose"],
            200,
            [["old prompt\nsecond line"]],
            False,
            True,
            1,
        ),
        (["new prompt", "--verbose"], 200, [["old prompt"]], True, False, 1),
        (["resume prompt"], 200, [["old prompt"], ["resume prompt"], ["later"]], True, True, 2),
        (["resume prompt"], 200, [["old prompt"], ["later"]], True, False, 2),
        (["old prompt"], 500, [[]], True, True, 1),
        (["old prompt"], 500, [[]], False, False, 1),
        (["old prompt"], None, [[]], True, True, 0),
    ],
    ids=[
        "no-legacy-prompt",
        "recorded-prompt-consumed",
        "explicit-resume-prompt-kept",
        "prompt-recorded-past-first-page",
        "prompt-on-no-page-kept",
        "unreadable-history-with-prior-session",
        "unreadable-history-fresh-session",
        "offline-with-prior-session",
    ],
)
async def test_claude_legacy_prompt_consumed(
    terminal_launch_args: list[str],
    items_status: int | None,
    pages: list[list[str]],
    has_prior_history: bool,
    expected: bool,
    requests: int,
) -> None:
    """Only a stored prompt already recorded as a user turn is omitted."""
    import httpx

    from omnigent.runner.native.orchestration import _claude_legacy_prompt_consumed

    requested_cursors: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_legacy/items"
        assert items_status is not None
        cursor = request.url.params.get("after")
        requested_cursors.append(cursor)
        index = 0 if cursor is None else int(cursor.removeprefix("item_")) + 1
        return httpx.Response(
            items_status,
            json={
                "data": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    }
                    for text in pages[index]
                ],
                "has_more": index < len(pages) - 1,
                "last_id": f"item_{index}",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        consumed = await _claude_legacy_prompt_consumed(
            server_client=client if items_status is not None else None,
            session_id="conv_legacy",
            terminal_launch_args=terminal_launch_args,
            has_prior_history=has_prior_history,
        )

    assert consumed is expected
    assert requested_cursors == [None, "item_0"][:requests]


@pytest.mark.parametrize(("last_id", "requests"), [(None, 1), ("item_0", 2)])
async def test_claude_prompt_in_history_stops_on_a_stalled_cursor(
    last_id: str | None, requests: int
) -> None:
    """A page that claims more items without a new cursor makes history unknown."""
    import httpx

    from omnigent.runner.native.orchestration import _claude_prompt_in_history

    requested_cursors: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_cursors.append(request.url.params.get("after"))
        return httpx.Response(200, json={"data": [], "has_more": True, "last_id": last_id})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        assert await _claude_prompt_in_history(client, "conv_legacy", "old prompt") is None

    assert requested_cursors == [None, "item_0"][:requests]


def _session_items_transport(
    history: list[dict[str, object]],
    *,
    honors_type_filter: bool,
    page_requests: list[dict[str, str]],
) -> httpx.MockTransport:
    """
    Serve a session's items with cursor and page semantics.

    :param history: Items in chronological order, each with a unique ``id``.
    :param honors_type_filter: ``False`` models a server that predates the ``type``
        parameter: it ignores the parameter and returns every item.
    :param page_requests: Receives the query parameters of every items request.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_long/items"
        page_requests.append(dict(request.url.params))
        wanted_type = request.url.params.get("type") if honors_type_filter else None
        rows = [row for row in history if wanted_type is None or row["type"] == wanted_type]
        after = request.url.params.get("after")
        start = (
            0
            if after is None
            else next(index for index, row in enumerate(rows) if row["id"] == after) + 1
        )
        limit = int(request.url.params["limit"])
        page = rows[start : start + limit]
        return httpx.Response(
            200,
            json={
                "data": page,
                "has_more": start + limit < len(rows),
                "last_id": page[-1]["id"] if page else None,
            },
        )

    return httpx.MockTransport(handler)


def _tool_call_item(index: int) -> dict[str, object]:
    return {"id": f"item_{index}", "type": "function_call", "name": "Bash", "arguments": "{}"}


def _user_message_item(index: int, text: str) -> dict[str, object]:
    return {
        "id": f"item_{index}",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }


def _assistant_message_item(index: int, text: str) -> dict[str, object]:
    return {
        "id": f"item_{index}",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


@pytest.mark.parametrize(
    "honors_type_filter", [True, False], ids=["current-server", "legacy-server"]
)
async def test_claude_prompt_in_history_requests_message_items_and_matches_user_turns_only(
    honors_type_filter: bool,
) -> None:
    """
    The scan asks for message items on any server, and a mixed history still matches correctly.

    The assistant copy of the prompt must not count as a user turn, and the user turn after
    it must. A legacy server returns all four items, and the user-turn check still finds it.
    """
    import httpx

    from omnigent.runner.native.orchestration import _claude_prompt_in_history

    history = [
        _tool_call_item(0),
        _assistant_message_item(1, "old prompt"),
        _tool_call_item(2),
        _user_message_item(3, "old prompt"),
    ]
    page_requests: list[dict[str, str]] = []
    transport = _session_items_transport(
        history, honors_type_filter=honors_type_filter, page_requests=page_requests
    )

    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        assert await _claude_prompt_in_history(client, "conv_long", "old prompt") is True

    assert len(page_requests) == 1
    assert page_requests[0]["type"] == "message"
    assert page_requests[0]["order"] == "asc"


@pytest.mark.parametrize(
    ("honors_type_filter", "prompt", "expected", "expected_requests"),
    [
        (True, "turn 7497", True, 3),
        (True, "never sent", False, 3),
        (False, "turn 7497", True, 8),
        (False, "never sent", False, 8),
    ],
    ids=[
        "current-server-found-on-last-message-page",
        "current-server-absent",
        "legacy-server-found-on-last-page",
        "legacy-server-absent",
    ],
)
async def test_claude_prompt_in_history_pages_a_long_tool_call_history(
    honors_type_filter: bool,
    prompt: str,
    expected: bool,
    expected_requests: int,
) -> None:
    """
    A 7,500-item history of which 2,500 are user messages.

    A server that honors ``type`` pages only the messages (three pages); a legacy server that
    ignores it pages every item (eight pages). The prompt is the last user message, so both
    reach it.
    """
    import httpx

    from omnigent.runner.native.orchestration import _claude_prompt_in_history

    history: list[dict[str, object]] = []
    for index in range(7500):
        if index % 3 == 0:
            history.append(_user_message_item(index, f"turn {index}"))
        else:
            history.append(_tool_call_item(index))
    page_requests: list[dict[str, str]] = []
    transport = _session_items_transport(
        history, honors_type_filter=honors_type_filter, page_requests=page_requests
    )

    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        assert await _claude_prompt_in_history(client, "conv_long", prompt) is expected

    assert len(page_requests) == expected_requests
    assert all(request["type"] == "message" for request in page_requests)


def test_build_claude_native_base_args_carries_pinned_permission_mode_into_resume() -> None:
    """
    A pinned ``--permission-mode`` reaches the cold-resume argv unchanged.

    The server pins a picker-confirmed mode into ``terminal_launch_args``
    precisely because this builder is the only thing a relaunch consults;
    the pass-through must land after ``--resume`` and survive the
    ``--model`` default so the resumed Claude opens in the chosen mode.
    """
    args = _build_claude_native_base_args(
        reasoning_effort=None,
        model_override="claude-opus-5",
        terminal_launch_args=["--permission-mode", "auto"],
        resume_external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
    )

    assert args == (
        "--resume",
        "02857840-6362-408f-b41f-309e396ed7c6",
        "--permission-mode",
        "auto",
        "--model",
        "claude-opus-5",
    )


def test_claude_terminal_env_unset_masks_credentials_with_api_key_helper() -> None:
    """Ambient keys and tokens must not override the selected helper."""
    config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
        api_key_helper="printf %s sk-gateway",
        model="gateway-served-claude",
    )
    env_unset = _claude_terminal_env_unset(config)
    assert "ANTHROPIC_API_KEY" in env_unset
    assert "ANTHROPIC_AUTH_TOKEN" in env_unset
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env_unset
    assert "CLAUDECODE" in env_unset
    assert "DATABRICKS_CONFIG_PROFILE" in env_unset


def test_claude_terminal_env_unset_without_helper_keeps_credentials() -> None:
    """Native login, Bedrock, and token-only gateways keep their credentials."""
    expected = ["DATABRICKS_CONFIG_PROFILE", "CLAUDECODE"]
    own_login_env_unset = _claude_terminal_env_unset(None)
    assert own_login_env_unset == expected
    assert "ANTHROPIC_API_KEY" not in own_login_env_unset
    assert "ANTHROPIC_AUTH_TOKEN" not in own_login_env_unset
    bedrock_like = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example"},
        api_key_helper=None,
        model="us.anthropic.claude-opus-4-5-20251101-v1:0",
    )
    bedrock_env_unset = _claude_terminal_env_unset(bedrock_like)
    assert bedrock_env_unset == expected
    assert "ANTHROPIC_API_KEY" not in bedrock_env_unset
    assert "ANTHROPIC_AUTH_TOKEN" not in bedrock_env_unset
    token_only = ClaudeNativeUcodeConfig(
        env={"CLAUDE_CODE_USE_GATEWAY": "1", "ANTHROPIC_AUTH_TOKEN": "test-token"},
    )
    assert _claude_terminal_env_unset(token_only) == expected
    assert build_native_claude_terminal_env(token_only)["ANTHROPIC_AUTH_TOKEN"] == "test-token"


def test_native_launch_passes_synthesized_model_as_flag() -> None:
    """A synthesized gateway model reaches the launch as ``--model``.

    ``_auto_create_claude_terminal`` feeds ``claude_config.model`` (populated
    by ambient Anthropic synthesis from ``ANTHROPIC_MODEL``) into the base
    args as the model default. This pins the end-to-end contract: a gateway
    model resolves to ``--model <id>`` so Claude Code doesn't launch with its
    own default that the gateway rejects.
    """
    config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
        api_key_helper="printf %s sk-gateway",
        model="gateway-served-claude",
    )
    # Mirrors the runner's precedence: session override wins, else the
    # provider/ucode gateway model becomes the --model default.
    args = _build_claude_native_base_args(
        reasoning_effort=None,
        model_override=None or config.model,
        terminal_launch_args=None,
    )
    assert args == ("--model", "gateway-served-claude")


def test_routed_launch_model_reaches_the_terminal_env_as_the_custom_slot() -> None:
    """A routed exact id is launchable AND switchable back to mid-session.

    Mirrors the runner's composition: the session override becomes
    ``--model`` and the same value is pinned into Claude Code's custom picker
    slot, which is the only spelling ``/model`` accepts for an id no family
    alias points at (``opus`` here resolves to the newer generation).
    """
    from omnigent.harnesses.claude_native.main import claude_config_with_launch_model_pinned
    from omnigent.models.claude_model_vocabulary import claude_model_command_arg

    config = ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gateway.example/anthropic",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5",
        },
        api_key_helper="printf %s sk-gateway",
        model="databricks-claude-opus-5",
    )
    session_model_override = "databricks-claude-opus-4-8"

    launched = claude_config_with_launch_model_pinned(config, session_model_override)
    assert launched is not None
    args = _build_claude_native_base_args(
        reasoning_effort=None,
        model_override=session_model_override,
        terminal_launch_args=None,
    )
    terminal_env = build_native_claude_terminal_env(launched)

    assert args == ("--model", "databricks-claude-opus-4-8")
    assert terminal_env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "databricks-claude-opus-4-8"
    assert (
        claude_model_command_arg(session_model_override, terminal_env)
        == "databricks-claude-opus-4-8"
    )


@pytest.mark.parametrize("credential", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_build_native_claude_terminal_env_rejects_credentials_on_helper_path(
    credential: str,
) -> None:
    """Config overrides must not reintroduce credentials that bypass the helper."""
    leaking = ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gateway.example/anthropic",
            credential: "sk-leaked",
        },
        api_key_helper="printf %s sk-gateway",
        model="gateway-served-claude",
    )
    with pytest.raises(RuntimeError, match=credential):
        build_native_claude_terminal_env(leaking)


@pytest.mark.parametrize(
    ("configured", "managed", "ambient", "disabled"),
    [
        ("https://gateway.example/anthropic", None, None, True),
        ("https://api.anthropic.com", None, None, False),
        (None, "https://gateway.example/anthropic", None, True),
        ("https://api.anthropic.com", "https://gateway.example/anthropic", None, True),
        ("https://gateway.example/anthropic", "https://api.anthropic.com", None, False),
        ("", None, "https://gateway.example/anthropic", True),
        (None, None, "https://gateway.example/anthropic", True),
        ("https://api.anthropic.com", None, "https://gateway.example/anthropic", False),
        ("https://gateway.example/anthropic", None, "https://api.anthropic.com", True),
        (None, None, None, False),
    ],
)
def test_claude_terminal_env_disables_refusal_fallback_for_effective_gateway(
    configured: str | None,
    managed: str | None,
    ambient: str | None,
    disabled: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The effective Anthropic endpoint decides whether canonical fallback is safe."""
    from omnigent.harnesses.claude_native import main as claude_native

    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": managed} if managed else {}})
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    if ambient is None:
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", ambient)
    config = (
        ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": configured} if configured else {})
        if configured is not None
        else None
    )

    terminal_env = build_native_claude_terminal_env(config)

    assert (terminal_env.get("CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK") == "1") is disabled


@pytest.mark.parametrize(
    ("base_url", "configured_flag", "expected_flag"),
    [
        ("https://gateway.example/anthropic", "0", "1"),
        ("https://api.anthropic.com", "0", "0"),
        ("https://api.anthropic.com", "1", "1"),
    ],
)
def test_claude_terminal_env_refusal_fallback_provider_override(
    base_url: str, configured_flag: str, expected_flag: str
) -> None:
    """Gateway launches force the guard; direct Anthropic keeps explicit preferences."""
    flag = "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"
    config = ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": base_url, flag: configured_flag})

    assert build_native_claude_terminal_env(config)[flag] == expected_flag


def test_claude_terminal_env_databricks_gateway_helper_path() -> None:
    """The Databricks ucode/profile gateway session, end to end through the env seams.

    A Databricks-gateway session has an ``apiKeyHelper`` (the Databricks auth
    command), ``ANTHROPIC_BASE_URL`` at the Databricks endpoint, a ucode model,
    and NO raw ``ANTHROPIC_API_KEY``; the runner also carries an ambient
    ``DATABRICKS_CONFIG_PROFILE``. This pins the real-user shape (not just a
    generic gateway): the terminal child must drop the Databricks profile and
    the raw key / nested-session marker, while ``apiKeyHelper`` +
    ``ANTHROPIC_BASE_URL`` + the model override survive so Claude Code still
    authenticates against Databricks via the helper.
    """
    config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://dbc-example.cloud.databricks.com/anthropic"},
        api_key_helper="databricks auth token --host https://dbc-example.cloud.databricks.com",
        model="databricks-claude-opus-4-8",
    )

    # The terminal child strips the ambient Databricks profile plus the raw
    # key / nested-session marker on the helper path.
    env_unset = _claude_terminal_env_unset(config)
    assert "DATABRICKS_CONFIG_PROFILE" in env_unset
    assert "ANTHROPIC_API_KEY" in env_unset
    assert "ANTHROPIC_AUTH_TOKEN" in env_unset
    assert "CLAUDECODE" in env_unset

    # The built terminal env preserves the gateway endpoint and never emits a
    # raw key (routing is via ANTHROPIC_BASE_URL + apiKeyHelper); the Databricks
    # profile is dropped via env_unset, not the built env.
    terminal_env = build_native_claude_terminal_env(config)
    assert terminal_env["ANTHROPIC_BASE_URL"] == (
        "https://dbc-example.cloud.databricks.com/anthropic"
    )
    assert "ANTHROPIC_API_KEY" not in terminal_env
    assert "DATABRICKS_CONFIG_PROFILE" not in terminal_env

    # The gateway model reaches the launch as ``--model`` so Claude Code
    # doesn't start on an Anthropic-direct default the gateway rejects; the
    # apiKeyHelper survives on the config for augment_claude_args to register.
    args = _build_claude_native_base_args(
        reasoning_effort=None,
        model_override=config.model,
        terminal_launch_args=None,
    )
    assert args == ("--model", "databricks-claude-opus-4-8")
    assert config.api_key_helper


@pytest.fixture
def bridge_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """
    Yield a bridge dir the claude-native bridge accepts.

    ``augment_claude_args`` validates the bridge dir against the real
    ``$TMPDIR/omnigent-<uid>/claude-native`` root, so a raw ``tmp_path`` is
    rejected. Point the bridge root and its trusted parent at the test's temp
    dir the way ``tests/harnesses/claude_native/test_claude_native_bridge.py`` does.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp directory.
    :returns: Bridge dir under the patched bridge root.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)
    return tmp_path


def _augmented(bridge_dir: Path, *, auto_harness: bool) -> list[str]:
    """Run the runner's own claude-native argv composition for one session shape."""
    from omnigent.harnesses.claude_native.bridge import augment_claude_args

    note, allowed = _routed_spawn_launch_args(auto_harness)
    return augment_claude_args(
        ("--model", "databricks-claude-sonnet-5"),
        bridge_dir=bridge_dir,
        python_executable="/venv/bin/python",
        append_system_prompt=note,
        allowed_tools=allowed,
    )


def test_auto_harness_launch_names_the_routed_spawn_tool_and_preapproves_it(
    bridge_dir: Path,
) -> None:
    """An auto-harness Claude launch carries the note AND the tool allowlist.

    Both halves of the live failure: the model reported
    ``mcp__omnigent__sys_session_create`` as nonexistent (no note, and the
    schema is deferred behind tool search), and Claude Code's don't-ask mode
    denied the Omnigent MCP call outright (no ``--allowedTools``).
    """
    args = _augmented(bridge_dir, auto_harness=True)

    assert args.count("--append-system-prompt-file") == 1
    assert "--append-system-prompt" not in args
    note = Path(args[args.index("--append-system-prompt-file") + 1]).read_text(encoding="utf-8")
    assert "mcp__omnigent__sys_session_create" in note
    assert "mcp__omnigent__sys_agent_list" in note
    # Bare spellings would send the model looking for a tool Claude does not
    # advertise, which is the bug.
    assert "`sys_session_create`" not in note
    allowed = args[args.index("--allowedTools") + 1].split(",")
    assert "mcp__omnigent__sys_session_create" in allowed
    assert "mcp__omnigent__sys_agent_list" in allowed
    assert "mcp__omnigent__sys_session_send" in allowed
    assert set(_ROUTED_SPAWN_ALLOWED_TOOLS) <= set(allowed)


def test_pinned_harness_launch_argv_is_unchanged(bridge_dir: Path) -> None:
    """A pinned session's argv must stay byte-identical to the pre-change one.

    The routed-spawn note and the tool allowlist are additions for auto-harness
    sessions only; leaking either into a pinned launch would change every
    non-routed native session's command line.
    """
    from omnigent.harnesses.claude_native.bridge import augment_claude_args

    baseline = augment_claude_args(
        ("--model", "databricks-claude-sonnet-5"),
        bridge_dir=bridge_dir,
        python_executable="/venv/bin/python",
    )

    assert _augmented(bridge_dir, auto_harness=False) == baseline
    assert "--append-system-prompt" not in baseline
    assert "--append-system-prompt-file" not in baseline
    assert "--allowedTools" not in baseline


def test_routed_spawn_launch_args_gate_is_off_without_auto_harness() -> None:
    assert _routed_spawn_launch_args(False) == (None, ())
    note, allowed = _routed_spawn_launch_args(True)
    assert note
    assert allowed == _ROUTED_SPAWN_ALLOWED_TOOLS


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--permission-mode", "auto"], "auto"),
        (["--permission-mode=acceptEdits"], "acceptEdits"),
        (["--permission-mode", "secret-value"], None),
        (["--permission-mode"], None),
        (["--model", "opus"], None),
        (["--permission-mode", "auto", "--permission-mode="], "auto"),
        (["--dangerously-skip-permissions"], "bypassPermissions"),
        # Claude applies the last mode it reads, in either spelling...
        (["--permission-mode", "auto", "--permission-mode=plan"], "plan"),
        # ...but the bypass flag wins over any mode.
        (["--permission-mode", "auto", "--dangerously-skip-permissions"], "bypassPermissions"),
        # Text after the ``--`` terminator is the prompt, not options.
        (["--permission-mode", "plan", "--", "--permission-mode=auto"], "plan"),
        (["--permission-mode", "plan", "--", "--dangerously-skip-permissions"], "plan"),
    ],
)
def test_claude_launch_permission_mode_logs_only_known_values(
    args: list[str], expected: str | None
) -> None:
    assert claude_launch_permission_mode(args) == expected


@pytest.mark.parametrize("role", [False, True], ids=["ordinary", "role"])
async def test_claude_launch_metadata_log_includes_permission_mode(
    caplog: pytest.LogCaptureFixture,
    role: bool,
) -> None:
    import logging

    import httpx

    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    mode = "plan" if role else "auto"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id="conv_auto",
        agent_id="agent",
        snapshot={
            "created_at": 0,
            "updated_at": 0,
            "terminal_launch_args": ["--permission-mode", mode],
            "labels": {PROJECT_IDENTITY_LABEL_KEY: "reviewer"} if role else {},
        },
    )

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://runner"
        ) as client:
            metadata = await _load_claude_launch_metadata(
                server_client=client,
                session_id="conv_auto",
                session_init=envelope,
            )

    assert not requests
    assert metadata.terminal_launch_args == ["--permission-mode", mode]

    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_launch_config_loaded"
    )
    assert f"permission_mode={mode}" in record.getMessage()
    assert record.attributes == {"permission_mode": mode}


async def test_claude_launch_metadata_log_excludes_unknown_permission_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
    )

    unknown_mode = "secret-value"
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id="conv_unknown",
        agent_id="agent",
        snapshot={
            "created_at": 0,
            "updated_at": 0,
            "terminal_launch_args": ["--permission-mode", unknown_mode],
        },
    )

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        await _load_claude_launch_metadata(
            server_client=None,  # type: ignore[arg-type]
            session_id="conv_unknown",
            session_init=envelope,
        )

    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_launch_config_loaded"
    )
    assert unknown_mode not in record.getMessage()
    assert unknown_mode not in record.attributes.values()
    assert "permission_mode" not in record.attributes


async def test_legacy_claude_launch_metadata_log_includes_permission_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"terminal_launch_args": ["--permission-mode=plan"]},
        )

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://runner"
        ) as client:
            await _load_legacy_claude_launch_metadata(client, "conv_plan")

    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_launch_config_loaded"
    )
    assert "permission_mode=plan" in record.getMessage()
    assert record.attributes == {"permission_mode": "plan"}


@pytest.mark.parametrize("result", [200, 404, 500, 503, "network", "timeout"])
async def test_legacy_claude_metadata_keeps_one_request_and_defaults(result: int | str) -> None:
    import httpx

    from omnigent.runner.native import orchestration

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == "/v1/sessions/conv_legacy"
        assert dict(request.url.params) == orchestration._SESSION_METADATA_PARAMS
        assert (
            request.extensions["timeout"]["read"] == orchestration._LAUNCH_CONFIG_FETCH_TIMEOUT_S
        )
        if result == "network":
            raise httpx.ConnectError("unavailable", request=request)
        if result == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        assert isinstance(result, int)
        return httpx.Response(
            result,
            json={
                "reasoning_effort": "high",
                "terminal_launch_args": ["--permission-mode", "plan"],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        metadata = await _load_claude_launch_metadata(
            server_client=client, session_id="conv_legacy", session_init=None
        )

    assert len(requests) == 1
    if result == 200:
        assert metadata.reasoning_effort == "high"
        assert metadata.terminal_launch_args == ["--permission-mode", "plan"]
    else:
        assert metadata == orchestration._ClaudeSessionLaunchMetadata()


@pytest.mark.parametrize("labels", [None, {}, {"ordinary": "1"}, "invalid"])
def test_ordinary_launch_args_do_not_import_factory(
    monkeypatch: pytest.MonkeyPatch, labels: object
) -> None:
    import builtins

    from omnigent.runner.native.orchestration import _factory_launch_args

    original_import = builtins.__import__

    def guarded_import(name: str, *args: object, **kwargs: object) -> object:
        assert name != "omnigent.factory" and not name.startswith("omnigent.factory.")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    launch_args = ["--dangerously-skip-permissions"]
    assert (
        _factory_launch_args(
            {"labels": labels, "terminal_launch_args": launch_args}, "claude-native"
        )
        is launch_args
    )


@pytest.mark.parametrize(
    ("labels", "harness_override", "expected"),
    [
        ({AUTO_HARNESS_LABEL_KEY: "1"}, None, True),
        # The sentinel is replaced once first-message routing resolves a
        # harness, so a session still carrying it is auto-harness too.
        ({}, "auto", True),
        ({}, "claude-native", False),
        ({AUTO_HARNESS_LABEL_KEY: "0"}, None, False),
        ({}, None, False),
    ],
    ids=["label", "sentinel", "pinned", "label-off", "neither"],
)
def test_envelope_metadata_reads_the_auto_harness_flag(
    labels: dict[str, str],
    harness_override: str | None,
    expected: bool,
) -> None:
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
    )

    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id="conv_abc",
        agent_id="agent",
        snapshot={
            "created_at": 0,
            "updated_at": 0,
            "labels": labels,
            "harness_override": harness_override,
        },
    )

    assert _claude_launch_metadata_from_envelope(envelope).auto_harness is expected


@pytest.mark.parametrize(
    ("labels", "harness_override", "expected"),
    [
        ({AUTO_HARNESS_LABEL_KEY: "1"}, None, True),
        ({}, "auto", True),
        ({}, "claude-native", False),
        ({}, None, False),
    ],
    ids=["label", "sentinel", "pinned", "neither"],
)
async def test_legacy_metadata_loader_reads_the_auto_harness_flag(
    labels: dict[str, str],
    harness_override: str | None,
    expected: bool,
) -> None:
    """The removable legacy snapshot path must parse the flag too.

    A server predating the init envelope still answers ``GET /v1/sessions``, and
    an auto-harness session launched through it needs the same note.
    """
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"labels": labels, "harness_override": harness_override},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        metadata = await _load_legacy_claude_launch_metadata(client, "conv_abc")

    assert metadata.auto_harness is expected


async def test_runner_launch_error_is_logged_before_cancellable_diagnostic_drain(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cancelling a blocked diagnostic drain must leave the launch error logged."""
    import asyncio
    import contextlib
    import logging
    import threading
    from unittest.mock import AsyncMock, Mock

    import httpx

    from omnigent.harnesses.claude_native import diagnostics
    from omnigent.runner.native import orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("omnigent.inference_config.load_runtime_inference_config", dict)
    monkeypatch.setattr("omnigent.config.load_effective_config", dict)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    # Keep application traceback renderers out of this synchronization test.
    logger = logging.getLogger(f"{__name__}.launch_failure")
    caplog.set_level(logging.ERROR, logger=logger.name)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(orchestration, "_logger", logger)
    session_id = "conv_launch_cancelled_during_drain"
    original_error = httpx.ConnectError("original launch transport failure")
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = original_error
    session_init = _claude_auto_create_session_init(session_id, bridge_dir)
    loop = asyncio.get_running_loop()
    closing = asyncio.Event()
    closed = asyncio.Event()
    release_close = threading.Event()

    def blocked_close(_session_id: str) -> None:
        loop.call_soon_threadsafe(closing.set)
        try:
            if not release_close.wait(timeout=30):
                raise TimeoutError("test did not release diagnostic close")
        finally:
            loop.call_soon_threadsafe(closed.set)

    follower = Mock(close=Mock(side_effect=blocked_close))
    monkeypatch.setattr(diagnostics, "ClaudeDebugLogFollower", lambda _: follower)
    task = asyncio.create_task(
        orchestration._auto_create_claude_terminal(
            session_id,
            registry,
            Mock(),
            server_client=AsyncMock(spec=httpx.AsyncClient),
            session_init=session_init,
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
        )
    )
    try:
        await asyncio.wait_for(closing.wait(), timeout=10)
        assert not closed.is_set()
        errors_before_cancel = [
            record
            for record in caplog.records
            if record.getMessage().startswith("Claude terminal tmux launch failed:")
        ]
        assert len(errors_before_cancel) == 1
        record = errors_before_cancel[0]
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert record.exc_info[1] is original_error
        assert getattr(record, "session_id", None) == session_id
        assert f"session={session_id}" in record.getMessage()
        task.cancel("cancelled during diagnostic cleanup")
        with pytest.raises(asyncio.CancelledError, match="cancelled during diagnostic cleanup"):
            await asyncio.wait_for(task, timeout=10)
        assert task.cancelled()
        assert not release_close.is_set()
        assert not closed.is_set()
        registry.launch_required_terminal.assert_awaited_once()
        follower.close.assert_called_once_with(session_id)
    finally:
        release_close.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        if closing.is_set():
            await asyncio.wait_for(closed.wait(), timeout=10)


@pytest.mark.parametrize(
    "command,args,spec_env,env_unset,inherit_env,expected_home,expected_config_dir",
    [
        # The pane inherits the runner env, so its selectors apply.
        ("claude", [], {}, [], True, "/home/runner", "/runner/claude"),
        # Without inheritance only the spec's explicit overrides remain.
        ("claude", [], {"HOME": "/home/spec"}, [], False, "/home/spec", None),
        # Spec overrides and removals are applied before launch.
        (
            "claude",
            [],
            {"CLAUDE_CONFIG_DIR": "/spec/claude"},
            [],
            True,
            "/home/runner",
            "/spec/claude",
        ),
        ("claude", [], {}, ["CLAUDE_CONFIG_DIR"], True, "/home/runner", None),
        # An ``env`` wrapper's assignments and -i apply after the spec.
        (
            "env",
            ["CLAUDE_CONFIG_DIR=/wrap/claude", "claude"],
            {},
            [],
            True,
            "/home/runner",
            "/wrap/claude",
        ),
        ("env", ["-i", "HOME=/home/wrapped", "claude"], {}, [], True, "/home/wrapped", None),
        # ``-S`` words are scanned for options again. ``tests/host`` checks the
        # remaining wrapper syntax against the real ``env``.
        (
            "env",
            ["-S", "- HOME=/split-home CLAUDE_CONFIG_DIR=/launch/claude claude"],
            {},
            [],
            True,
            "/split-home",
            "/launch/claude",
        ),
        # ``-S`` expands ``${NAME}`` from the pre-wrapper environment.
        (
            "env",
            ["-S", "CLAUDE_CONFIG_DIR=${HOME}/claude claude"],
            {},
            [],
            True,
            "/home/runner",
            "/home/runner/claude",
        ),
    ],
)
def test_claude_terminal_launch_env_matches_pane_environment(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    args: list[str],
    spec_env: dict[str, str],
    env_unset: list[str],
    inherit_env: bool,
    expected_home: str,
    expected_config_dir: str | None,
) -> None:
    """
    Trust seeding sees the environment the Claude pane process starts with.

    :param command: Launch command, e.g. ``"env"``.
    :param args: Launch args, e.g. ``["CLAUDE_CONFIG_DIR=/wrap/claude", "claude"]``.
    :param spec_env: Terminal spec env overrides.
    :param env_unset: Terminal spec env removals.
    :param inherit_env: Whether the pane inherits the runner environment.
    :param expected_home: Expected ``HOME`` in the launch env.
    :param expected_config_dir: Expected ``CLAUDE_CONFIG_DIR``, or ``None`` when unset.
    """
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    monkeypatch.setenv("HOME", "/home/runner")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/runner/claude")
    spec = TerminalEnvSpec(
        command=command, args=args, env=spec_env, env_unset=env_unset, inherit_env=inherit_env
    )

    env = orchestration._claude_terminal_launch_env(spec)

    assert env.get("HOME") == expected_home
    assert env.get("CLAUDE_CONFIG_DIR") == expected_config_dir
    if not inherit_env:
        # Ambient runner selectors must not leak into a non-inheriting pane,
        # which adds only its UTF-8 locale default.
        assert {key: value for key, value in env.items() if key not in ("LANG", "LC_ALL")} == (
            spec_env
        )


def test_claude_terminal_launch_env_expands_the_pane_locale_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``env -S`` sees the UTF-8 locale the pane adds when the runner sets none."""
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    spec = TerminalEnvSpec(command="env", args=["-S", "CLAUDE_CONFIG_DIR=/cfg/${LANG} claude"])

    assert orchestration._claude_terminal_launch_env(spec)["CLAUDE_CONFIG_DIR"] == "/cfg/C.UTF-8"


@pytest.mark.parametrize("secret_name", sorted(RUNNER_AUTH_SECRET_ENV_VARS))
def test_claude_trust_seeding_never_expands_runner_auth_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secret_name: str,
) -> None:
    """
    Runner-auth secrets are removed before ``env -S`` expansion, as in the pane.

    Neither the runner environment nor a spec override can put the value into
    the selected config directory or the workspace.

    :param secret_name: A runner-auth secret variable name.
    """
    from omnigent.harnesses.claude_native.bridge import ensure_claude_workspace_trusted
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    token = "dummy-binding-token"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    monkeypatch.setenv(secret_name, token)
    spec = TerminalEnvSpec(
        command="env",
        args=["-S", f"CLAUDE_CONFIG_DIR=cfg${{{secret_name}}} claude"],
        env={secret_name: token},
    )

    env = orchestration._claude_terminal_launch_env(spec)
    ensure_claude_workspace_trusted(workspace, env=env)

    assert secret_name not in env
    assert env["CLAUDE_CONFIG_DIR"] == "cfg"
    assert (workspace / "cfg" / ".claude.json").is_file()
    assert not any(token in str(path) for path in tmp_path.rglob("*"))


def test_claude_terminal_launch_cwd_uses_terminal_os_env_resolution(tmp_path: Path) -> None:
    """
    Trust seeding resolves the pane cwd the way terminal creation does.

    An explicit ``os_env`` cwd wins, and ``inherit`` takes the parent os_env's
    cwd, both resolved through symlinks like the launched pane's cwd.
    """
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner.native import orchestration

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    link = tmp_path / "link"
    link.symlink_to(workspace)
    explicit = TerminalEnvSpec(os_env=OSEnvSpec(type="caller_process", cwd=str(link)))
    inherited = TerminalEnvSpec(os_env="inherit")
    parent = OSEnvSpec(type="caller_process", cwd=str(link))

    assert orchestration._claude_terminal_launch_cwd(explicit, None) == workspace.resolve()
    assert orchestration._claude_terminal_launch_cwd(inherited, parent) == workspace.resolve()


def test_claude_terminal_launch_cwd_applies_env_chdir(tmp_path: Path) -> None:
    """An ``env --chdir`` wrapper moves the seeded cwd to Claude's real cwd."""
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner.native import orchestration

    workspace = tmp_path / "workspace"
    (workspace / "sub").mkdir(parents=True)
    os_env = OSEnvSpec(type="caller_process", cwd=str(workspace))
    for args in (["--chdir=sub", "claude"], ["-C", str(workspace / "sub"), "claude"]):
        spec = TerminalEnvSpec(command="env", args=args, os_env=os_env)
        assert (
            orchestration._claude_terminal_launch_cwd(spec, None) == (workspace / "sub").resolve()
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any directory")
def test_claude_terminal_launch_cwd_rejects_an_unsearchable_env_chdir_target(
    tmp_path: Path,
) -> None:
    """``env -C`` cannot enter a directory without search permission, so seeding stops."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner.native import orchestration

    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o600)
    spec = TerminalEnvSpec(
        command="env",
        args=["-C", "locked", "claude"],
        os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)),
    )
    try:
        with pytest.raises(OmnigentError) as excinfo:
            orchestration._claude_terminal_launch_cwd(spec, None)
    finally:
        locked.chmod(0o700)
    assert excinfo.value.code == ErrorCode.WORKSPACE_MISSING


@pytest.mark.parametrize(
    "args",
    [
        ["-v", "CLAUDE_CONFIG_DIR=wrap/claude", "claude"],
        ["-S", "CLAUDE_CONFIG_DIR='wrap/claude claude"],
        ["-S", "CLAUDE_CONFIG_DIR=$HOME/claude claude"],
        ["-S", "CLAUDE_CONFIG_DIR=wrap\\_claude claude"],
        ["-S", "CLAUDE_CONFIG_DIR=wrap/claude claude #comment"],
        ["-S", "CLAUDE_CONFIG_DIR=wrap/claude\vclaude"],
        ["A=1", "env", "-v", "CLAUDE_CONFIG_DIR=wrap/claude", "claude"],
    ],
    ids=[
        "unmodeled-option",
        "unbalanced-quote",
        "variable-expansion",
        "escape",
        "comment",
        "version-dependent-separator",
        "unsupported-nested-env",
    ],
)
def test_claude_terminal_launch_env_keeps_pre_wrapper_env_for_unparsed_env_forms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    args: list[str],
) -> None:
    """
    Unmodeled wrappers use the pre-wrapper environment and log the fallback without values.

    :param args: Wrapper args the parser cannot model.
    """
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    runner_config = tmp_path / "runner-claude"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(runner_config))
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)

    with caplog.at_level(logging.INFO, logger=orchestration._logger.name):
        env = orchestration._claude_terminal_launch_env(TerminalEnvSpec(command="env", args=args))
    assert env["CLAUDE_CONFIG_DIR"] == str(runner_config)
    assert any(
        record.levelno == logging.INFO and "env wrapper form is not modeled" in record.getMessage()
        for record in caplog.records
    )
    values = [
        arg.partition("CLAUDE_CONFIG_DIR=")[2] for arg in args if "CLAUDE_CONFIG_DIR=" in arg
    ]
    assert values and all(value not in caplog.text for value in values)

    from omnigent.mcp_disabled_servers import McpStrictModeError

    with pytest.raises(McpStrictModeError, match="configured env wrapper") as refused:
        orchestration._claude_terminal_launch_env(
            TerminalEnvSpec(command="env", args=args), require_resolved=True
        )
    assert all(value not in str(refused.value) for value in values)


def test_unparsed_env_wrapper_seeds_the_runner_config_not_a_literal_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Seeding with a fallback launch env writes the runner's selected config.

    The unexpanded ``$HOME`` text must not become a literal directory in the
    workspace.
    """
    from omnigent.harnesses.claude_native.bridge import ensure_claude_workspace_trusted
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    runner_config = tmp_path / "runner-claude"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(runner_config))
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    spec = TerminalEnvSpec(command="env", args=["-S", "CLAUDE_CONFIG_DIR=$HOME/claude claude"])

    ensure_claude_workspace_trusted(workspace, env=orchestration._claude_terminal_launch_env(spec))

    assert (runner_config / ".claude.json").is_file()
    assert sorted(path.name for path in workspace.iterdir()) == []


def _claude_auto_create_session_init(session_id: str, workspace: Path):
    """
    Build the session-init envelope ``_auto_create_claude_terminal`` consumes.

    :param session_id: Session id, e.g. ``"conv_seed_launch_env"``.
    :param workspace: Session workspace, e.g. the ``bridge_dir`` fixture.
    :returns: A :class:`RunnerSessionInitEnvelope` rooted at *workspace*.
    """
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )

    return RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=session_id,
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(created_at=0, updated_at=0, workspace=str(workspace)),
    )


async def _auto_create_claude_terminal_for_test(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    workspace: Path,
    registry: object,
    publish_event: object | None = None,
    agent_spec: object | None = None,
    server_client: object | None = None,
) -> None:
    """
    Run ``_auto_create_claude_terminal`` with host config and diagnostics stubbed.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param session_id: Session id, e.g. ``"conv_seed_launch_env"``.
    :param workspace: Session workspace, e.g. the ``bridge_dir`` fixture.
    :param registry: Session resource registry double.
    :param publish_event: Event publisher double; a plain ``Mock`` by default.
    :param agent_spec: The session's agent spec, or ``None`` for none.
    :param server_client: The server client; an ``AsyncMock`` by default.
    :returns: None. Raises whatever the auto-create path raises.
    """
    from unittest.mock import AsyncMock, Mock

    import httpx

    from omnigent.harnesses.claude_native import diagnostics
    from omnigent.runner.native import orchestration

    monkeypatch.setattr("omnigent.inference_config.load_runtime_inference_config", dict)
    monkeypatch.setattr("omnigent.config.load_effective_config", dict)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    monkeypatch.setattr(diagnostics, "ClaudeDebugLogFollower", lambda _: Mock())
    await orchestration._auto_create_claude_terminal(
        session_id,
        registry,
        publish_event if publish_event is not None else Mock(),
        server_client=server_client or AsyncMock(spec=httpx.AsyncClient),
        session_init=_claude_auto_create_session_init(session_id, workspace),
        auth_token_factory=lambda: None,
        resolve_launch_config=AsyncMock(return_value=None),
        agent_spec=agent_spec,
    )


@pytest.mark.parametrize(
    ("command", "stdin_enabled"),
    [
        pytest.param("claude", True, id="claude"),
        pytest.param("claude", False, id="default-off"),
        pytest.param("/opt/tools/claude-pinned", True, id="/opt/tools/claude-pinned"),
    ],
)
async def test_auto_launch_prepares_configured_caller_settings(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    stdin_enabled: bool,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from omnigent.harnesses.claude_native import settings_validation
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.runner.resource_registry import SessionResourceRegistry

    # A distinct caller shell catches baseline selection overriding composed settings.
    caller_env = {"CALLER_VALUE": "configured"}
    real_shell = shutil.which("bash") if os.name == "posix" else None
    caller_shell = bridge_dir / "caller" / "bash"
    if real_shell is not None:
        caller_shell.parent.mkdir()
        caller_shell.write_text(f'#!/bin/sh\nexec {shlex.quote(real_shell)} "$@"\n')
        caller_shell.chmod(0o700)
        caller_env["CLAUDE_CODE_SHELL"] = str(caller_shell)
        monkeypatch.setenv("SHELL", real_shell)
    registry = Mock(spec=SessionResourceRegistry)
    validator = AsyncMock()
    monkeypatch.setattr(settings_validation, "validate_caller_settings", validator)
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, args, cfg=None: [
            "--settings",
            json.dumps({"env": caller_env}),
            *args,
        ],
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: command
    )
    observed = []

    async def launch(*, spec, prepare_terminal, **kwargs):
        assert "OMNIGENT_CLAUDE_REAL_SHELL" not in spec.env
        assert "CLAUDE_CODE_SHELL" not in spec.env
        private = bridge_dir / f"terminal-private-{len(observed)}"
        private.mkdir(mode=0o700)
        instance = TerminalInstance(
            name="claude",
            session_key="main",
            command=spec.command,
            args=list(spec.args),
            private_dir=private,
            socket_path=private / "tmux.sock",
            os_env=Mock(cwd=bridge_dir),
            inherit_env=False,
            env=spec.env,
        )
        try:
            await prepare_terminal(instance)
            settings = json.loads((private / "claude-caller-settings.json").read_text())
            observed.append(settings)
            if not stdin_enabled:
                # The config-edit guard pins the hook launch environment on top
                # of the caller's env; baseline selection must not override either.
                hook_pins = {name: os.environ.get(name, "") for name in _CLAUDE_HOOK_ENV_PINS}
                assert settings["env"] == {**caller_env, **hook_pins}
            if real_shell is not None:
                if command == "claude" and stdin_enabled:
                    assert settings["env"]["OMNIGENT_CLAUDE_REAL_SHELL"] == str(caller_shell)
                    completed = subprocess.run(
                        [settings["env"]["CLAUDE_CODE_SHELL"], "-c", 'printf "%s" "$SHELL"'],
                        env={**os.environ, **settings["env"]},
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=True,
                    )
                    assert completed.stdout == str(caller_shell)
                else:
                    assert "OMNIGENT_CLAUDE_REAL_SHELL" not in settings["env"]
                    assert settings["env"]["CLAUDE_CODE_SHELL"] == str(caller_shell)
        finally:
            await instance.close()
        raise RuntimeError("stop after composition")

    registry.launch_required_terminal.side_effect = launch
    # Reusing the registry across off/on/off launches catches stale startup snapshots.
    states = (True,) if stdin_enabled else (False, True, False)
    for stdin_enabled in states:
        if stdin_enabled:
            monkeypatch.setenv("OMNIGENT_FEATURES", "claude_empty_stdin_shell")
        else:
            monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
        with pytest.raises(RuntimeError, match="stop after composition"):
            await _auto_create_claude_terminal_for_test(
                monkeypatch,
                session_id="conv_caller_settings",
                workspace=bridge_dir,
                registry=registry,
            )
    assert observed[0]["env"]["CALLER_VALUE"] == "configured"
    assert "UserPromptSubmit" in observed[0]["hooks"]
    assert validator.await_args.kwargs["selected_command"] == command


async def test_claude_launch_gets_factory_text_without_the_prompt_block_note(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from omnigent.runner import session_instructions
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.runtime import project_instructions_notice as notice

    session_id = "conv_claude_factory"
    monkeypatch.setattr(session_instructions, "_latest", {})
    monkeypatch.setattr(session_instructions, "_notice_servers", set())
    monkeypatch.setattr(session_instructions, "_launch_nonce", {})
    session_instructions.remember_notice_server(session_id, True)
    mandate = notice.FACTORY_PROJECT_NOTICE_HEADING + "\nShip weekly."
    session_instructions.remember_session_instructions(session_id, mandate)
    registry = Mock(spec=SessionResourceRegistry)
    registry.launch_required_terminal.side_effect = RuntimeError("stop at launch")
    with pytest.raises(RuntimeError, match="stop at launch"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id=session_id, workspace=bridge_dir, registry=registry
        )
    # Claude reads updates from its hidden channel, so its prompt never trusts a nonce block.
    args = registry.launch_required_terminal.await_args.kwargs["spec"].args
    launch = Path(args[args.index("--append-system-prompt-file") + 1]).read_text()
    assert "Ship weekly." in launch
    assert session_instructions.session_instructions_nonce(session_id) is None
    assert "nonce=" not in launch


@pytest.mark.parametrize("portable_skill", [True, False], ids=["portable-skill", "no-skills"])
async def test_auto_create_claude_terminal_seeds_trust_with_launch_env(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    portable_skill: bool,
) -> None:
    """
    Terminal auto-create hands the pane's launch env to trust seeding.

    A launch-only ``CLAUDE_CONFIG_DIR`` (here from an ``env`` wrapper) must
    reach the seeder, and seeding must happen before the terminal launches.
    The portable-skill ``--add-dir`` overlay is trusted only when it is passed.

    :param portable_skill: Whether the workspace has a portable skill to stage.
    """
    from unittest.mock import Mock

    from omnigent.runner.resource_registry import SessionResourceRegistry

    seeded: list[tuple[Path, dict[str, str] | None, tuple[Path, ...]]] = []
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop after seeding")

    def record_seed(
        workspace: Path,
        env: dict[str, str] | None = None,
        *,
        added_dirs: tuple[Path, ...] = (),
    ) -> None:
        registry.launch_required_terminal.assert_not_called()
        seeded.append((workspace, env, added_dirs))

    if portable_skill:
        skill = bridge_dir / ".agents" / "skills" / "portable" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: portable\ndescription: Portable skill\n---\nBody.\n")
    monkeypatch.setenv("HOME", str(bridge_dir / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/runner/claude")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted", record_seed
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: [
            "CLAUDE_CONFIG_DIR=/launch/claude",
            "claude",
            *cli_args,
        ],
    )

    with pytest.raises(RuntimeError, match="stop after seeding"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id="conv_seed_launch_env", workspace=bridge_dir, registry=registry
        )

    assert len(seeded) == 1
    workspace, env, added_dirs = seeded[0]
    assert workspace == Path(bridge_dir).resolve()
    assert env is not None
    assert env["CLAUDE_CONFIG_DIR"] == "/launch/claude"
    registry.launch_required_terminal.assert_awaited_once()
    launch_args = registry.launch_required_terminal.await_args.kwargs["spec"].args
    if portable_skill:
        overlay = launch_args[launch_args.index("--add-dir") + 1]
        assert added_dirs == (Path(overlay),)
    else:
        assert "--add-dir" not in launch_args
        assert added_dirs == ()


@pytest.mark.parametrize("publication_stage", ["before-reset", "during-launch"])
async def test_auto_create_claude_terminal_logs_stage_timings(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publication_stage: str,
) -> None:
    """A launch logs its stages, fences stale writes and restores publication authority."""
    import logging
    from unittest.mock import AsyncMock, Mock

    from omnigent.harnesses.claude_native import bridge
    from omnigent.runner import session_instructions as instructions
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.terminals import TerminalRegistry
    from tests.runner.helpers import make_test_terminal_instance

    session_id = "conv_timed_launch"
    for state in ("_latest", "_latest_update", "_given", "_pending"):
        monkeypatch.setattr(instructions, state, {})
    monkeypatch.setattr(instructions, "_retired", set())
    instructions.remember_given_instructions(session_id, "A")
    instructions.transfer_session_instructions(session_id, "conv_replacement")
    update_text = "Shared project guidance."
    launch_text = f"Saved checkpoint.\n\n{update_text}"
    instructions.remember_session_instructions(session_id, launch_text, update_text)
    delayed = instructions.claim_instructions_publication()
    prepare_bridge_dir = bridge.prepare_bridge_dir

    def prepare_with_delayed_write(*args, **kwargs):
        prepared = prepare_bridge_dir(*args, **kwargs)
        if publication_stage == "before-reset":
            instructions.deliver_in_claim_order(prepared, "B", publication=delayed)
            for name in (
                bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE,
                bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
            ):
                assert not (prepared / name).exists()
        return prepared

    monkeypatch.setattr(bridge, "prepare_bridge_dir", prepare_with_delayed_write)
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)

    async def launch(**kwargs):
        nonlocal delayed
        args = kwargs["spec"].args
        startup = Path(args[args.index("--append-system-prompt-file") + 1]).read_text()
        assert launch_text in startup
        if publication_stage == "during-launch":
            delayed = instructions.claim_instructions_publication()
        instance = make_test_terminal_instance("claude", "main", bridge_dir)
        terminals._by_conversation[session_id] = {("claude", "main"): instance}
        return instance

    monkeypatch.setattr(terminals, "launch", AsyncMock(side_effect=launch))
    # Stop right after the launch row: the steps past it need a live pane.
    publish_event = Mock(side_effect=RuntimeError("stop after launch"))
    # Keep the real trust seeder away from the developer's ~/.claude.json.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted",
        lambda *_args, **_kwargs: None,
    )

    with (
        caplog.at_level(logging.INFO, logger="omnigent.runner.app"),
        pytest.raises(RuntimeError, match="stop after launch"),
    ):
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id=session_id,
            workspace=bridge_dir,
            registry=registry,
            publish_event=publish_event,
        )

    shared = bridge.bridge_dir_for_bridge_id(session_id)
    instructions.deliver_in_claim_order(shared, "B", publication=delayed)
    for name in (
        bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE,
        bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
    ):
        assert not (shared / name).exists()
    instructions.remember_session_instructions(
        session_id, f"Newer checkpoint.\n\n{update_text}", update_text
    )
    assert instructions.session_instructions_update(session_id) is None
    newest = instructions.claim_instructions_publication(session_id)
    assert newest > 0
    instructions.deliver_in_claim_order(shared, "D", publication=newest)
    for name in (
        bridge.CLAUDE_INSTRUCTIONS_UPDATE_FILE,
        bridge.CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
    ):
        assert (shared / name).read_text().endswith("D")

    (record,) = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_terminal_launched"
    ]
    assert record.attributes["terminal_id"] == "terminal_claude_main"
    stages = (
        "bridge",
        "launch_metadata",
        "resume_transcript",
        "launch_config",
        "catalog",
        "prepare_terminal",
        "tmux_launch",
    )
    for stage in stages:
        assert record.attributes[f"{stage}_ms"] >= 0
    assert record.attributes["total_ms"] >= sum(
        record.attributes[f"{stage}_ms"] for stage in stages
    ) - len(stages)


@pytest.mark.parametrize(
    "subagent_started,turn_started",
    [(True, True), (True, False), (False, True), (False, False)],
)
async def test_auto_create_claude_terminal_cleans_routers_when_trust_seeding_fails(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    subagent_started: bool,
    turn_started: bool,
) -> None:
    """
    A trust-seeding failure releases only the routers this launch started.

    Seeding runs after the subagent and turn routers start but before the
    forwarder that normally shuts them down exists, so a malformed config must
    not leave them running. A router this launch did not start is not shut
    down, because a ``None`` handle would close whichever router a replacement
    session registered.

    :param subagent_started: Whether this launch started a subagent router.
    :param turn_started: Whether this launch started a turn router.
    """
    from unittest.mock import Mock

    from omnigent.runner.native import orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry

    subagent_router = object() if subagent_started else None
    turn_router = object() if turn_started else None
    shutdowns: list[tuple[str, object]] = []

    async def record_subagent_shutdown(_session_id: str, router: object) -> None:
        shutdowns.append(("subagent", router))

    async def record_turn_shutdown(_session_id: str, router: object) -> None:
        shutdowns.append(("turn", router))

    def failing_seed(*_args: object, **_kwargs: object) -> None:
        raise ValueError("config is not a JSON object")

    monkeypatch.setattr(
        orchestration,
        "_start_subagent_router_for_native_session",
        lambda *_a, **_k: (bridge_dir if subagent_started else None, subagent_router),
    )
    monkeypatch.setattr(
        orchestration, "_start_turn_router_for_native_session", lambda *_a, **_k: turn_router
    )
    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", record_subagent_shutdown)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", record_turn_shutdown)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted", failing_seed
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}

    with pytest.raises(ValueError, match="config is not a JSON object"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id="conv_seed_failure_routers",
            workspace=bridge_dir,
            registry=registry,
        )

    expected = []
    if subagent_started:
        expected.append(("subagent", subagent_router))
    if turn_started:
        expected.append(("turn", turn_router))
    assert shutdowns == expected
    registry.launch_required_terminal.assert_not_called()


@pytest.mark.parametrize(
    "shutdown_error,propagated",
    [
        (RuntimeError("subagent shutdown failed"), ValueError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["failed", "cancelled"],
)
async def test_auto_create_claude_terminal_seed_cleanup_attempts_both_shutdowns(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    shutdown_error: BaseException,
    propagated: type[BaseException],
) -> None:
    """
    A failed or cancelled router shutdown does not skip the other one.

    A shutdown failure is logged and the trust-seeding error propagates. A
    cancellation propagates after both shutdowns have run.

    :param shutdown_error: What the first shutdown raises.
    :param propagated: The exception type the launch must raise.
    """
    from unittest.mock import Mock

    from omnigent.runner.native import orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry

    subagent_router = object()
    turn_router = object()
    shutdowns: list[str] = []

    async def failing_subagent_shutdown(_session_id: str, _router: object) -> None:
        shutdowns.append("subagent")
        raise shutdown_error

    async def record_turn_shutdown(_session_id: str, _router: object) -> None:
        shutdowns.append("turn")

    def failing_seed(*_args: object, **_kwargs: object) -> None:
        raise ValueError("config is not a JSON object")

    monkeypatch.setattr(
        orchestration,
        "_start_subagent_router_for_native_session",
        lambda *_a, **_k: (bridge_dir, subagent_router),
    )
    monkeypatch.setattr(
        orchestration, "_start_turn_router_for_native_session", lambda *_a, **_k: turn_router
    )
    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", failing_subagent_shutdown)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", record_turn_shutdown)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted", failing_seed
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}

    with pytest.raises(propagated):
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id="conv_cleanup_failure", workspace=bridge_dir, registry=registry
        )

    assert shutdowns == ["subagent", "turn"]
    registry.launch_required_terminal.assert_not_called()


@pytest.mark.parametrize(
    "config_dir,legacy_in_cwd,expected,wrapped,user_only",
    [
        ("relcfg", False, "sub/relcfg/.claude.json", True, False),
        ("", True, "sub/.config.json", True, False),
        ("relcfg", False, "sub/relcfg/.claude.json", True, True),
        ("relcfg", False, "relcfg/.claude.json", False, True),
    ],
    ids=["relative-config", "empty-config", "wrapped-user-scopes", "direct-user-scopes"],
)
async def test_auto_create_claude_terminal_seeds_env_chdir_with_relative_config_dir(
    bridge_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_dir: str,
    legacy_in_cwd: bool,
    expected: str,
    wrapped: bool,
    user_only: bool,
) -> None:
    """
    ``env -C`` and a relative or empty ``CLAUDE_CONFIG_DIR`` compose in auto-create.

    The wrapper moves Claude's cwd first; the config dir then resolves against
    that cwd, and the trust key names it. The real seeder writes the file, and
    strict MCP mode reads the settings that cwd and config dir select.

    :param config_dir: ``CLAUDE_CONFIG_DIR`` assigned by the wrapper.
    :param legacy_in_cwd: Whether a legacy ``.config.json`` exists in the cwd.
    :param expected: Expected config file relative to the workspace.
    """
    import json
    from unittest.mock import Mock

    from omnigent.runner.resource_registry import SessionResourceRegistry
    from tests._helpers.mcp_disabled_servers import (
        isolate_claude_settings,
        write_mcp_inheritance,
    )

    workspace = isolate_claude_settings(monkeypatch, tmp_path / "workspace")
    (workspace / "sub").mkdir(parents=True)
    if legacy_in_cwd:
        (workspace / "sub" / ".config.json").write_text("{}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if wrapped:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", config_dir)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    write_mcp_inheritance({"inherit": False})
    inherited = {
        workspace / "sub/.claude/settings.json": "launch_project",
        (workspace / "sub" if wrapped else workspace)
        / config_dir
        / "settings.json": "launch_user",
        workspace / ".claude/settings.json": "workspace_project",
    }
    for path, name in inherited.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "{invalid project JSON"
            if user_only and name != "launch_user"
            else json.dumps({"allowedMcpServers": [{"serverName": name}]})
        )
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command",
        lambda *_a, **_k: "env" if wrapped else "claude",
    )

    def launch_args(_harness, cli_args, cfg=None):
        scopes = ["--setting-sources", "project", "--setting-sources=user"] if user_only else []
        if not wrapped:
            return [*scopes, *cli_args]
        return [
            "-C",
            "sub",
            *(["--"] if user_only else []),
            f"CLAUDE_CONFIG_DIR={config_dir}",
            "claude",
            *scopes,
            *cli_args,
        ]

    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        launch_args,
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop after seeding")

    with pytest.raises(RuntimeError, match="stop after seeding"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id="conv_seed_env_chdir", workspace=workspace, registry=registry
        )

    data = json.loads((workspace / expected).read_text())
    launch_cwd = workspace / "sub" if wrapped else workspace
    assert data["projects"][str(launch_cwd.resolve())]["hasTrustDialogAccepted"] is True
    assert not (tmp_path / "home" / ".claude.json").exists()
    launch_args = registry.launch_required_terminal.call_args.kwargs["spec"].args
    settings = json.loads(Path(launch_args[launch_args.index("--settings") + 1]).read_text())
    # ``workspace`` is the launch cwd's Git root, which Claude also reads.
    denied = (
        ["launch_user"] if user_only else ["launch_user", "launch_project", "workspace_project"]
    )
    assert settings["deniedMcpServers"] == [{"serverName": name} for name in denied]


@pytest.mark.parametrize(
    ("config_source", "launch_dir"),
    [
        ("wrapper-assigned", "sub"),
        ("wrapper-assigned", "s" * 180),
        ("wrapper-assigned", "a" * 200 + "/" + "b" * 100),
        # The pane's sandbox filters the ambient variable out, so Claude uses $HOME/.claude.
        ("ambient-only", "sub"),
        # An explicitly passed-through variable reaches Claude, so its folder is pinned.
        ("passed-through", "sub"),
    ],
    ids=[
        "wrapper-short",
        "wrapper-over-200",
        "wrapper-over-255",
        "ambient-only",
        "passed-through",
    ],
)
async def test_sandboxed_wrapped_launch_reads_transcripts_from_its_launch_project_folder(
    bridge_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_source: str,
    launch_dir: str,
) -> None:
    from unittest.mock import Mock

    from claude_agent_sdk._internal.sessions import _sanitize_path

    from omnigent.harnesses.claude_native import bridge as claude_native_bridge
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import AgentSpec

    workspace = tmp_path / "workspace"
    (workspace / launch_dir).mkdir(parents=True)
    home = tmp_path / "home"
    ambient_config = tmp_path / "ambient-config"
    monkeypatch.setenv("HOME", str(home))
    if config_source == "wrapper-assigned":
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ambient_config))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    wrapper_args = ["CLAUDE_CONFIG_DIR=relcfg"] if config_source == "wrapper-assigned" else []
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: [
            "-C",
            launch_dir,
            *wrapper_args,
            "claude",
            *cli_args,
        ],
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop after seeding")
    passthrough = ["CLAUDE_CONFIG_DIR"] if config_source == "passed-through" else None
    sandboxed = AgentSpec(
        spec_version=1,
        name="sandboxed",
        os_env=OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", env_passthrough=passthrough),
        ),
    )

    with pytest.raises(RuntimeError, match="stop after seeding"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id="conv_sandboxed_chdir",
            workspace=workspace,
            registry=registry,
            agent_spec=sandboxed,
        )

    launch_cwd = (workspace / launch_dir).resolve()
    # The SDK's copy of the CLI's naming rule; a long name is cut short and hashed.
    project_name = _sanitize_path(str(launch_cwd))
    configured_projects = {
        "wrapper-assigned": launch_cwd / "relcfg" / "projects",
        "ambient-only": home / ".claude" / "projects",
        "passed-through": ambient_config / "projects",
    }
    project = configured_projects[config_source] / project_name
    project.mkdir(parents=True, exist_ok=True)
    transcript = project / "session-1.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "assistant-1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session_bridge = claude_native_bridge.bridge_dir_for_bridge_id("conv_sandboxed_chdir")
    claude_native_bridge.record_hook_event(
        session_bridge,
        {
            "hook_event_name": "SessionStart",
            "session_id": "session-1",
            "transcript_path": str(transcript),
        },
    )
    root = claude_native_bridge.sandboxed_transcript_root(session_bridge)

    assert root == project
    assert claude_native_bridge.read_transcript_path(session_bridge) == transcript
    items = claude_native_bridge.read_transcript_items_from_offset(
        transcript, 0, start_line=0, agent_name="claude-native-ui", transcript_root=root
    ).items
    assert [item.item_type for item in items] == ["message"]


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "env-wrapper"])
@pytest.mark.parametrize("shape", ["regular", "symlinked-out"])
async def test_sandboxed_auto_launch_resumes_a_local_transcript_in_its_launch_project(
    bridge_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    shape: str,
) -> None:
    from unittest.mock import Mock

    from claude_agent_sdk._internal.sessions import _sanitize_path

    from omnigent.harnesses.claude_native import bridge as native_bridge
    from omnigent.harnesses.claude_native import main as native_main
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.native import native_terminal
    from omnigent.runner.native import orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import AgentSpec

    workspace = tmp_path / "workspace"
    (workspace / "sub").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command",
        lambda *_a, **_k: "env" if wrapped else "claude",
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, args, cfg=None: (
            ["-C", "sub", "CLAUDE_CONFIG_DIR=relcfg", "claude", *args] if wrapped else list(args)
        ),
    )
    launch_cwd = workspace / "sub" if wrapped else workspace
    config = launch_cwd / "relcfg" if wrapped else tmp_path / "config"
    project = config / "projects" / _sanitize_path(str(launch_cwd.resolve()))
    project.mkdir(parents=True)
    native_id = "55555555-5555-5555-5555-555555555555"
    target = project / f"{native_id}.jsonl"
    outside = tmp_path / "outside.jsonl"
    content = json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user"}}) + "\n"
    outside.write_text(content)
    if shape == "regular":
        target.write_text(content)
    else:
        target.symlink_to(outside)
    session_id = "conv_sandboxed_resume"
    session_bridge = native_bridge.bridge_dir_for_bridge_id(session_id)
    native_bridge.record_hook_event(
        session_bridge, {"hook_event_name": "SessionStart", "session_id": native_id}
    )

    async def no_sleep(delay: float) -> None:
        del delay

    # The server can't return the session's history, so the local transcript is resumed.
    monkeypatch.setattr(native_terminal, "_sleep", no_sleep)
    history = httpx.MockTransport(lambda _request: httpx.Response(500, json={"error": {}}))
    fallback = Mock(wraps=native_main._is_resumable_claude_transcript)
    monkeypatch.setattr(native_main, "_is_resumable_claude_transcript", fallback)
    resolve_cwd = Mock(wraps=orchestration._claude_terminal_launch_cwd)
    resolve_env = Mock(wraps=orchestration._resolve_claude_terminal_launch_env)
    monkeypatch.setattr(orchestration, "_claude_terminal_launch_cwd", resolve_cwd)
    monkeypatch.setattr(orchestration, "_resolve_claude_terminal_launch_env", resolve_env)
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop at launch")
    sandboxed = AgentSpec(
        spec_version=1,
        name="sandboxed",
        os_env=OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", env_passthrough=["CLAUDE_CONFIG_DIR"]),
        ),
    )
    async with httpx.AsyncClient(transport=history, base_url="https://example.com") as client:
        with pytest.raises(RuntimeError, match="stop at launch"):
            await _auto_create_claude_terminal_for_test(
                monkeypatch,
                session_id=session_id,
                workspace=workspace,
                registry=registry,
                agent_spec=sandboxed,
                server_client=client,
            )
    root = native_bridge.sandboxed_transcript_root(session_bridge)
    assert fallback.call_args.args == (target, root)
    assert root == project
    args = registry.launch_required_terminal.call_args.kwargs["spec"].args
    assert ("--resume" in args) is (shape == "regular")
    if shape == "regular":
        assert args[args.index("--resume") + 1] == native_id
    assert resolve_cwd.call_count == resolve_env.call_count == 1
    with pytest.raises(PermissionError):
        native_bridge.open_transcript(outside, root)


@pytest.mark.parametrize(
    "name", ["shared-project_1", "", "../other", "a/b", "a\\b", ".", "..", "a" * 65, "CON", "lpt0"]
)
def test_launch_project_folder_name_override(tmp_path: Path, name: str) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.runner.native import orchestration

    env = {"CLAUDE_CONFIG_DIR": "config", "CLAUDE_CODE_PROJECT_DIR_NAME": name}
    if name != "shared-project_1":
        with pytest.raises(OmnigentError, match="CLAUDE_CODE_PROJECT_DIR_NAME"):
            orchestration._claude_launch_project_dir(tmp_path, env)
        return
    project = orchestration._claude_launch_project_dir(tmp_path, env)
    assert project == tmp_path / "config" / "projects" / name


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "env-wrapper"])
@pytest.mark.parametrize(
    "name,config_home,expected_config_home",
    [
        ("shared-project_1", "config", "config"),
        ("../other", "config", "config"),
        pytest.param(None, "relcfg/cafe\u0301", "relcfg/caf\u00e9", id="nfc-explicit-config-home"),
        pytest.param(None, None, "home/caf\u00e9/.claude", id="nfc-default-config-home"),
    ],
)
def test_sandboxed_launch_project_folder_override(
    tmp_path: Path,
    wrapped: bool,
    name: str | None,
    config_home: str | None,
    expected_config_home: str,
) -> None:
    from claude_agent_sdk._internal.sessions import _sanitize_path

    from omnigent.errors import OmnigentError
    from omnigent.inner.datamodel import TerminalEnvSpec
    from omnigent.runner.native import orchestration

    assignments = {"HOME": "home/cafe\u0301"}
    if config_home is not None:
        assignments["CLAUDE_CONFIG_DIR"] = config_home
    if name is not None:
        assignments["CLAUDE_CODE_PROJECT_DIR_NAME"] = name
    spec = TerminalEnvSpec(
        command="env" if wrapped else "claude",
        inherit_env=False,
        args=[*(f"{key}={value}" for key, value in assignments.items()), "claude"]
        if wrapped
        else [],
        env={} if wrapped else assignments,
    )
    env, resolved = orchestration._resolve_claude_terminal_launch_env(spec)
    assert resolved
    if name in {None, "shared-project_1"}:
        assert orchestration._claude_launch_project_dir(
            tmp_path, env
        ) == tmp_path / expected_config_home / "projects" / (name or _sanitize_path(str(tmp_path)))
    else:
        with pytest.raises(OmnigentError, match="CLAUDE_CODE_PROJECT_DIR_NAME"):
            orchestration._claude_launch_project_dir(tmp_path, env)


@pytest.mark.parametrize(
    "target_folder,hidden_exceptions",
    [
        pytest.param(None, None, id="escaping-refused"),
        pytest.param(".venv", None, id="default-hidden-exception"),
        pytest.param(".custom", [".custom"], id="configured-hidden-exception"),
    ],
)
async def test_sandboxed_launch_authorizes_a_symlinked_transcript_folder(
    bridge_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_folder: str | None,
    hidden_exceptions: list[str] | None,
) -> None:
    # A config alias may reach an allowed hidden folder, but not escape its write grant.
    from unittest.mock import Mock

    from claude_agent_sdk._internal.sessions import _sanitize_path

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import AgentSpec

    workspace = tmp_path / "workspace"
    (workspace / "relcfg").mkdir(parents=True)
    host_projects = (
        tmp_path / "host-home" / ".claude" / "projects"
        if target_folder is None
        else workspace / target_folder / "claude-config" / "projects"
    )
    host_projects.mkdir(parents=True)
    (workspace / "relcfg" / "projects").symlink_to(host_projects, target_is_directory=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: [
            "CLAUDE_CONFIG_DIR=relcfg",
            "claude",
            *cli_args,
        ],
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("launched")
    sandboxed = AgentSpec(
        spec_version=1,
        name="sandboxed",
        os_env=OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(
                type="linux_bwrap", write_paths=["."], cwd_allow_hidden=hidden_exceptions
            ),
        ),
    )

    with pytest.raises(OmnigentError if target_folder is None else RuntimeError) as result:
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id="conv_sandboxed_escape",
            workspace=workspace,
            registry=registry,
            agent_spec=sandboxed,
        )

    host_project = host_projects / _sanitize_path(str(workspace.resolve()))
    session_bridge = claude_native_bridge.bridge_dir_for_bridge_id("conv_sandboxed_escape")
    root = claude_native_bridge.sandboxed_transcript_root(session_bridge)
    if target_folder is None:
        assert isinstance(result.value, OmnigentError)
        assert result.value.code == ErrorCode.INVALID_INPUT
        assert not host_project.exists()
        assert root == claude_native_bridge.REFUSE_TRANSCRIPT_READS
    else:
        assert str(result.value) == "launched"
        registry.launch_required_terminal.assert_called_once()
        assert isinstance(root, claude_native_bridge.PinnedTranscriptRoot)
        assert root.resolved == str(host_project)


@pytest.mark.parametrize(
    "hazard",
    ["opaque-wrapper", "grant-over-records", "grant-over-marker", "grant-over-marker-alias"],
)
async def test_sandboxed_launch_refuses_when_its_transcript_folder_cannot_be_trusted(
    bridge_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hazard: str
) -> None:
    # Either hazard would let the session's transcripts land, or its record change,
    # where the host can't follow, so the launch must not start.
    from unittest.mock import Mock

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import AgentSpec

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    if hazard == "opaque-wrapper":
        # A shell wrapper picks its own config dir, which the runner can't see.
        monkeypatch.setattr(
            "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "sh"
        )
        monkeypatch.setattr(
            "omnigent.harness_startup_config.resolve_harness_args",
            lambda _harness, cli_args, cfg=None: [
                "-c",
                'CLAUDE_CONFIG_DIR=cfg exec claude "$@"',
                "claude",
                *cli_args,
            ],
        )
        write_paths = None
    elif hazard in {"grant-over-marker", "grant-over-marker-alias"}:
        session_bridge = claude_native_bridge.bridge_dir_for_bridge_id("conv_sandboxed_refused")
        marker_dir = claude_native_bridge._sandboxed_transcript_marker(session_bridge).parent
        if hazard == "grant-over-marker-alias":
            marker_dir.mkdir(parents=True)
            alias = workspace / "marker-alias"
            alias.symlink_to(marker_dir, target_is_directory=True)
            write_paths = [str(alias)]
        else:
            write_paths = [str(marker_dir)]
    else:
        # The bridge root is the test's temp dir, so this grant covers the records.
        write_paths = [str(tmp_path)]
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("launched")
    sandboxed = AgentSpec(
        spec_version=1,
        name="sandboxed",
        os_env=OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", write_paths=write_paths),
        ),
    )

    # A started launch would raise the registry's "launched" error instead.
    with pytest.raises(OmnigentError) as refused:
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id="conv_sandboxed_refused",
            workspace=workspace,
            registry=registry,
            agent_spec=sandboxed,
        )

    assert refused.value.code == ErrorCode.INVALID_INPUT
    if hazard == "opaque-wrapper":
        assert str(refused.value) == (
            "Cannot resolve this sandboxed Claude terminal's launch command to Claude. "
            "Use a command that resolves to claude, or use the default launch."
        )
    session_bridge = claude_native_bridge.bridge_dir_for_bridge_id("conv_sandboxed_refused")
    root = claude_native_bridge.sandboxed_transcript_root(session_bridge)
    assert root is not None
    assert claude_native_bridge.contained_transcript_path(workspace / "x.jsonl", root) is None


async def test_auto_create_claude_terminal_refuses_unresolved_strict_mcp_wrapper(
    bridge_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict discovery refuses an unresolved wrapper before seeding or launching."""
    from unittest.mock import Mock

    from omnigent.mcp_disabled_servers import McpStrictModeError
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from tests._helpers.mcp_disabled_servers import write_mcp_inheritance

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    write_mcp_inheritance({"inherit": False})
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: ["-v", "claude", *cli_args],
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {}

    with pytest.raises(McpStrictModeError, match="configured env wrapper"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch,
            session_id="strict_unresolved_wrapper",
            workspace=bridge_dir,
            registry=registry,
        )

    registry.launch_required_terminal.assert_not_called()


@pytest.mark.parametrize(
    "form", ["default", "env", "env-v", "sh", "env-other"], ids=lambda form: form
)
async def test_auto_create_claude_terminal_preaccepts_bypass_only_for_resolved_wrapper(
    bridge_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """
    Settings-derived bypass consent needs a positively resolved launch environment.

    Only Claude itself, or a modeled ``env`` wrapper of it, is resolved. Opaque or
    unmodeled wrappers may change the config dir, so consent is left to the dialog.
    The runner and wrapper config dirs differ, and only the one Claude reads asks
    for bypass.

    :param form: The launch form: the default command, a modeled ``env``, an
        unmodeled ``env -v``, an opaque shell wrapper, or ``env`` of another program.
    """
    from unittest.mock import Mock

    from omnigent.runner.resource_registry import SessionResourceRegistry
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    resolved = form in {"default", "env"}
    workspace = isolate_claude_settings(monkeypatch, tmp_path / "workspace")
    runner_config = tmp_path / "runner-config"
    wrapper_config = tmp_path / "wrapper-config"
    bypass = json.dumps({"permissions": {"defaultMode": "bypassPermissions"}})
    # Only the dir a resolved launch reads asks for bypass; unresolved forms must
    # not fall back to the runner's dir, which does.
    reads_wrapper = form == "env"
    runner_config.mkdir()
    wrapper_config.mkdir()
    (runner_config / "settings.json").write_text("{}" if reads_wrapper else bypass)
    (wrapper_config / "settings.json").write_text(bypass if reads_wrapper else "{}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(runner_config))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    command = {"default": "claude", "sh": "sh"}.get(form, "env")
    assignment = f"CLAUDE_CONFIG_DIR={wrapper_config}"

    def launch_args(_harness, cli_args, cfg=None):
        return {
            "default": list(cli_args),
            "env": [assignment, "claude", *cli_args],
            "env-v": ["-v", assignment, "claude", *cli_args],
            "sh": ["-c", f'{assignment} exec claude "$@"', "sh", *cli_args],
            "env-other": [assignment, "other-tool", *cli_args],
        }[form]

    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: command
    )
    monkeypatch.setattr("omnigent.harness_startup_config.resolve_harness_args", launch_args)
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop after seeding")

    with pytest.raises(RuntimeError, match="stop after seeding"):
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id="conv_bypass_consent", workspace=workspace, registry=registry
        )

    launch_args = registry.launch_required_terminal.call_args.kwargs["spec"].args
    settings = json.loads(Path(launch_args[launch_args.index("--settings") + 1]).read_text())
    assert (settings.get("skipDangerousModePermissionPrompt") is True) is resolved


@pytest.mark.parametrize(
    "chdir_args",
    [["-C", "missing"], ["-C", ""], ["--chdir="]],
    ids=["missing", "empty", "empty-long"],
)
async def test_auto_create_claude_terminal_rejects_missing_env_chdir_target(
    bridge_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chdir_args: list[str],
) -> None:
    """
    A missing or empty ``env --chdir`` target fails before seeding and launch.

    The real ``env`` refuses to start in such a directory, so seeding must not
    create it (and with it a trusted config) and turn the launch into a
    success.

    :param chdir_args: The wrapper's ``-C``/``--chdir`` arguments.
    """
    from unittest.mock import Mock

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runner.resource_registry import SessionResourceRegistry

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Relative, so a wrongly accepted target would put it under that cwd.
    config_dir = f"{tmp_path.name}-config"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: [
            *chdir_args,
            f"CLAUDE_CONFIG_DIR={config_dir}",
            "claude",
            *cli_args,
        ],
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface_env.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}

    with pytest.raises(OmnigentError) as excinfo:
        await _auto_create_claude_terminal_for_test(
            monkeypatch, session_id="conv_missing_chdir", workspace=workspace, registry=registry
        )

    assert excinfo.value.code == ErrorCode.WORKSPACE_MISSING
    assert sorted(path.name for path in workspace.iterdir()) == []
    assert not (Path.cwd() / config_dir).exists()
    registry.launch_required_terminal.assert_not_called()


def test_claude_terminal_env_unsets_tmux_for_bash_tool_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude's Bash commands must not reach the private tmux server running Claude."""
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    env_file = build_native_claude_terminal_env(None)["CLAUDE_ENV_FILE"]

    # Claude Code sources the env file before each Bash command it runs.
    result = subprocess.run(
        ["bash", "-c", f'. {shlex.quote(env_file)}; echo "${{TMUX-unset}} ${{TMUX_PANE-unset}}"'],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TMUX": "/tmp/omnigent-terminal-ab12/tmux.sock,4242,0",
            "TMUX_PANE": "%0",
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "unset unset"


@pytest.mark.parametrize("source", ["ambient", "provider"])
def test_claude_terminal_env_keeps_a_user_claude_env_file(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """A user's own CLAUDE_ENV_FILE is left in place instead of the tmux scrub."""
    user_file = "/home/user/claude-env.sh"
    config = None
    if source == "ambient":
        monkeypatch.setenv("CLAUDE_ENV_FILE", user_file)
    else:
        monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
        config = ClaudeNativeUcodeConfig(env={"CLAUDE_ENV_FILE": user_file})

    terminal_env = build_native_claude_terminal_env(config)

    assert terminal_env.get("CLAUDE_ENV_FILE", user_file) == user_file


@pytest.mark.parametrize("source", ["ambient", "provider"])
def test_claude_terminal_env_keeps_a_user_api_timeout(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """A user's own API_TIMEOUT_MS wins over the default request timeout."""
    config = None
    if source == "ambient":
        monkeypatch.setenv("API_TIMEOUT_MS", "600000")
    else:
        monkeypatch.delenv("API_TIMEOUT_MS", raising=False)
        config = ClaudeNativeUcodeConfig(env={"API_TIMEOUT_MS": "600000"})

    terminal_env = build_native_claude_terminal_env(config)

    if source == "provider":
        assert terminal_env["API_TIMEOUT_MS"] == "600000"
    else:
        assert "API_TIMEOUT_MS" not in terminal_env
