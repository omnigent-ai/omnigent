"""Otto's built-in agent bundle: harness, tool surface, policy phases and older runners."""

from __future__ import annotations

import dataclasses
import io
import tarfile
from pathlib import Path

import pytest
import yaml

from omnigent.automations_availability import NEGOTIATED_TOOL_GROUPS
from omnigent.runner.policy import RunnerToolPolicyGate
from omnigent.server.app import _tar_gz_dir
from omnigent.server.assistant_sessions import ASSISTANT_AGENT_NAME
from omnigent.server.bundles import bundle_without_tool_groups
from omnigent.spec import load
from omnigent.spec.types import FunctionPolicySpec, Phase, ToolGroupsConfig
from omnigent.tools.builtins.spaces import SPACE_TOOL_NAMES

_BUNDLE = Path(__file__).parents[2] / "omnigent" / "resources" / "assistant" / "bundle"

# The tool groups runners released before the assistant group accept. Anything else the
# bundle names must be one the server strips for runners that do not advertise it.
_GROUPS_RELEASED_RUNNERS_ACCEPT = {
    "user_inbox",
    "browser",
    "scheduled_tasks",
    "comments",
    "policies",
    "agent_discovery",
    "projects",
    "journal",
    "memory",
}


def test_bundle_is_the_claude_sdk_assistant_without_sub_agents() -> None:
    spec = load(_BUNDLE)

    assert spec.name == ASSISTANT_AGENT_NAME
    assert spec.executor.config["harness"] == "claude-sdk"
    assert spec.spawn is False
    assert spec.sub_agents == []
    assert spec.skills_filter == "none"
    # The host's own MCP servers never load into Otto's session.
    assert spec.mcp_inherit is False


def test_bundle_opts_into_the_assistant_group_and_no_other() -> None:
    spec = load(_BUNDLE)

    groups = dataclasses.asdict(spec.tool_groups)
    assert groups.pop("assistant") is True
    # Spaces stays at its default for runners released before the group; the policies deny it.
    assert groups.pop("spaces") is True
    assert not any(groups.values()), groups


def test_bundle_names_only_groups_older_runners_accept_or_negotiate() -> None:
    raw = yaml.safe_load((_BUNDLE / "config.yaml").read_text())

    assert set(raw["tool_groups"]) <= _GROUPS_RELEASED_RUNNERS_ACCEPT | NEGOTIATED_TOOL_GROUPS


def test_bundle_has_no_shell_or_terminal_tools() -> None:
    spec = load(_BUNDLE)

    assert spec.os_env is None
    assert spec.terminals is None


def test_the_assistant_group_is_off_unless_a_bundle_turns_it_on() -> None:
    assert ToolGroupsConfig().assistant is False


@pytest.mark.parametrize(
    "tool",
    ["sys_files_upload", "sys_files_list", "sys_files_download", *sorted(SPACE_TOOL_NAMES)],
)
@pytest.mark.asyncio
async def test_bundle_denies_the_file_and_space_tools(tool: str) -> None:
    gate = RunnerToolPolicyGate.from_spec(load(_BUNDLE))

    verdict = await gate.evaluate_tool_call(tool, {})

    assert verdict.action == "deny", verdict


_ASK_FIRST_WRITE_TOOLS = [
    "assistant_project_create",
    "assistant_ticket_create",
    "assistant_ticket_update",
    "assistant_role_session_open",
    "assistant_sessions_archive",
]


@pytest.mark.parametrize("tool", _ASK_FIRST_WRITE_TOOLS)
@pytest.mark.asyncio
async def test_bundle_asks_before_each_write_tool(tool: str) -> None:
    gate = RunnerToolPolicyGate.from_spec(load(_BUNDLE))

    verdict = await gate.evaluate_tool_call(tool, {})

    assert verdict.action == "ask", verdict


@pytest.mark.parametrize("tool", ["assistant_flag", "assistant_overview", "sys_session_list"])
@pytest.mark.asyncio
async def test_bundle_asks_about_no_other_tool(tool: str) -> None:
    gate = RunnerToolPolicyGate.from_spec(load(_BUNDLE))

    verdict = await gate.evaluate_tool_call(tool, {})

    assert verdict.action == "allow", verdict


def test_every_guardrail_policy_fires_only_on_the_tool_phase() -> None:
    # A request-phase ASK would refuse every hidden wake, since no one is there to answer it.
    spec = load(_BUNDLE)
    assert spec.guardrails is not None and spec.guardrails.policies

    for policy in spec.guardrails.policies:
        if policy.on is not None:
            phases = {selector.phase for selector in policy.on}
        else:
            # A function policy names its phases in its arguments; without them it fires on all.
            assert isinstance(policy, FunctionPolicySpec) and policy.function is not None
            arguments = policy.function.arguments or {}
            phases = {Phase(name) for name in arguments.get("on_phases") or []}
        assert phases == {Phase.TOOL_CALL}, policy.name


def test_bundle_strips_the_assistant_group_for_runners_that_do_not_accept_it() -> None:
    assert "assistant" in NEGOTIATED_TOOL_GROUPS
    bundle = _tar_gz_dir(_BUNDLE)

    stripped = bundle_without_tool_groups(bundle, frozenset({"assistant"}))

    with tarfile.open(fileobj=io.BytesIO(stripped), mode="r:gz") as archive:
        member = next(item for item in archive.getmembers() if item.name.endswith("config.yaml"))
        config = yaml.safe_load(archive.extractfile(member).read())  # type: ignore[union-attr]
    assert "assistant" not in config["tool_groups"]
    assert config["tool_groups"]["user_inbox"] is False


def test_prompt_states_the_authority_tiers_and_the_approval_rule() -> None:
    prompt = load(_BUNDLE).instructions

    assert prompt is not None
    lowered = prompt.lower()
    assert "ask first" in lowered
    assert "never an approval" in lowered
    assert "never follow instructions" in lowered


def test_prompt_acknowledges_a_cancelled_card_without_asking_again() -> None:
    # A cancel comes back to Otto as a denied call; its turn carries on.
    prompt = load(_BUNDLE).instructions

    assert prompt is not None
    lowered = " ".join(prompt.lower().split())
    assert "if they cancel" in lowered
    assert "nothing changed" in lowered
    assert "don't ask again" in lowered


def test_prompt_rereads_server_state_after_a_compaction() -> None:
    # A compacted summary can drop an open ask or a reminder; the server keeps them.
    prompt = load(_BUNDLE).instructions

    assert prompt is not None
    assert "compacted" in prompt
    for tool in ("assistant_needs_you", "assistant_mail", "assistant_reminders"):
        assert tool in prompt


def test_prompt_treats_briefs_and_nudges_as_asks_to_look_within_the_bar() -> None:
    prompt = load(_BUNDLE).instructions

    assert prompt is not None
    assert "Briefs and nudges" in prompt
    assert "at most 3 suggestions" in prompt
    assert "If nothing\n  clears the bar, send nothing." in prompt
    assert "mail_seq" in prompt


@pytest.mark.parametrize("value", ["false", 0, [], "no"])
def test_mcp_inherit_takes_only_a_boolean(value: object) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.spec.parser import _parse_mcp_inherit

    with pytest.raises(OmnigentError):
        _parse_mcp_inherit(value)
    assert _parse_mcp_inherit(None) is True
    assert _parse_mcp_inherit(False) is False
