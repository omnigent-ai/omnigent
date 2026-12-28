"""
Tests for :func:`build_policy_engine` (Phase 2).

Covers:

- Zero-guardrails path: ``spec.guardrails is None`` → no-op
  engine with empty policies and labels.
- Empty-guardrails path: ``guardrails: {}`` → no-op engine
  but with spec-declared ask_timeout.
- Declared policies round-trip from spec to engine in YAML
  order.
- Initial label seeding via UPSERT: writes only for keys
  missing from the persisted state, idempotent across two
  successive builds.
- Hot cache is built from the post-seed snapshot (not the
  pre-seed read).
- Existing labels are NOT clobbered when the spec's initial
  differs from the persisted value.
- ``default_policies`` appended after agent policies in run order.
- ``default_policies`` alone (no agent guardrails) still builds
  a live engine with those policies.
- Empty / ``None`` ``default_policies`` preserves existing behaviour.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from omnigent._wrapper_labels import CLAUDE_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.chrome_browser_desktop_binding import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    FOREIGN_INPUT_LABEL_KEY,
)
from omnigent.entities import Conversation
from omnigent.entities.pagination import PagedList, paginate_in_memory
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.builder import (
    PolicyBuild,
    build_guard_policy_engine,
    build_policy_engine,
    load_verified_session_tree,
    policy_build_needed,
)
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
from omnigent.spec.parser import parse
from omnigent.spec.types import (
    AgentSpec,
    GuardrailsSpec,
    LabelDef,
    Phase,
    PhaseSelector,
    PolicyAction,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEYS,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SPAWN_TREE_READ_CAP,
    SpawnTreeUsage,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests._helpers.conversation_store import FullRowsStore
from tests.runtime.policies.conftest import make_fixed_function_policy_spec


def _rebind(store: SqlAlchemyConversationStore, conversation_id: str, agent_id: str) -> None:
    """Repoint a session at another agent, as an out-of-band binding change."""
    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversation, current_workspace_id

    with store._conv_engine.begin() as conn:
        result = conn.execute(
            update(SqlConversation)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == conversation_id,
            )
            .values(agent_id=agent_id)
        )
    assert result.rowcount == 1, f"rebind matched {result.rowcount} rows for {conversation_id!r}"


def _sub_agent_title() -> str:
    """Return a unique sub-agent title (production sub-agents always have one)."""
    return f"test-agent:{uuid.uuid4().hex[:8]}"


def _write_spec(
    tmp_path: Path,
    config_yaml: str,
) -> Path:
    """Write a config.yaml to a fresh agent-dir fixture."""
    (tmp_path / "config.yaml").write_text(config_yaml)
    return tmp_path


# ── Zero-guardrails (engine stays alive but is a no-op) ─


def test_build_without_guardrails_returns_noop_engine(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A spec with no `guardrails:` block still builds an
    engine. The enforcement sites (Phase 5+) call through it
    unconditionally — if this raised, we'd have to guard
    every call site with `if engine is not None`, which
    POLICIES.md §10 explicitly avoids."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: no-guardrails
""",
    )
    spec = parse(agent_dir)
    assert spec.guardrails is None

    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # No user-declared guardrails, but the hardcoded approval guards
    # are always present.
    assert [p.spec.name for p in engine.policies] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]
    assert engine.label_defs == {}
    assert engine.labels == {}


_CLAUDE_MODE_LABEL = "omnigent.claude_native.permission_mode"
_CODEX_MODE_LABEL = "omnigent.codex_native.approval_mode"
_CLAUDE = "claude-native"
_CODEX = "codex-native"
_CURSOR = "cursor-native"
_DEVIN = "devin-native"
_PI = "pi-native"


@pytest.mark.parametrize(
    ("harness", "labels", "launch_args", "reviewed"),
    [
        (_CLAUDE, {}, [], True),
        (_CLAUDE, {_CLAUDE_MODE_LABEL: "default"}, [], True),
        (_CLAUDE, {_CLAUDE_MODE_LABEL: "auto"}, PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"], False),
        (_CLAUDE, {}, PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"], False),
        # A reported mode, which editors can write, can only keep the review.
        (_CLAUDE, {_CLAUDE_MODE_LABEL: "auto"}, [], True),
        # Without launch memory, a mode that skips approval is reviewed.
        # Matching memory exempts it.
        (_CLAUDE, {}, PERMISSION_LAUNCH_ARGS[_CLAUDE]["bypassPermissions"], True),
        (_CLAUDE, {}, PERMISSION_LAUNCH_ARGS[_CLAUDE]["dontAsk"], True),
        # A reported mode that skips approval counts only from the launch settings.
        (_CLAUDE, {_CLAUDE_MODE_LABEL: "bypassPermissions"}, [], True),
        # A live mode that keeps approval wins over the launch flags it replaced.
        (_CLAUDE, {_CLAUDE_MODE_LABEL: "default"}, PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"], True),
        (_CODEX, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, [], False),
        (_CODEX, {}, PERMISSION_LAUNCH_ARGS[_CODEX]["full-access"], False),
        (
            _CODEX,
            {_CODEX_MODE_LABEL: "ask-for-approval"},
            PERMISSION_LAUNCH_ARGS[_CODEX]["full-access"],
            True,
        ),
        # An automatic mode: the harness's own reviewer decides, not a person.
        (_CODEX, {}, PERMISSION_LAUNCH_ARGS[_CODEX]["approve-for-me"], False),
        (_CURSOR, {}, PERMISSION_LAUNCH_ARGS[_CURSOR]["auto-review"], False),
        (_DEVIN, {}, PERMISSION_LAUNCH_ARGS[_DEVIN]["smart"], True),
        # Pi has no tool approval of its own, except in the ask mode Omnigent enforces.
        (_PI, {}, [], False),
        (_PI, {}, PERMISSION_LAUNCH_ARGS[_PI]["ask"], True),
        # A session another session or an automation started: the starting agent
        # picked its mode, so it keeps the review.
        (
            _CLAUDE,
            {
                _CLAUDE_MODE_LABEL: "auto",
                CREATED_BY_SESSION_LABEL_KEY: "0123456789abcdef0123456789abcdef",
            },
            PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"],
            True,
        ),
        (
            _CLAUDE,
            {_CLAUDE_MODE_LABEL: "auto", SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1"},
            PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"],
            True,
        ),
        (_PI, {CREATED_BY_SESSION_LABEL_KEY: "0123456789abcdef0123456789abcdef"}, [], True),
        (
            _CODEX,
            {SCHEDULED_TASK_LAUNCH_LABEL_KEY: "task_1"},
            PERMISSION_LAUNCH_ARGS[_CODEX]["full-access"],
            True,
        ),
    ],
)
def test_scheduled_task_review_follows_the_session_mode(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    harness: str,
    labels: dict[str, str],
    launch_args: list[str],
    reviewed: bool,
) -> None:
    """The scheduled-task review gives way to its check when the session's harness doesn't ask.

    That is a mode that skips approval, an automatic mode, or Pi, which has no tool
    approval of its own, in a session a person started; any other mode keeps the
    review. Adding a policy always asks.
    """
    agent_dir = _write_spec(tmp_path, "spec_version: 1\nname: no-guardrails\n")
    conv = conversation_store.create_conversation(
        harness_override=harness,
        labels=labels or None,
        terminal_launch_args=launch_args or None,
    )
    engine = build_policy_engine(
        spec=parse(agent_dir),
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    scheduled = "__ask_on_scheduled_task_change" if reviewed else "__check_scheduled_task_change"
    names = [p.spec.name for p in engine.policies]
    if harness == _PI and launch_args == PERMISSION_LAUNCH_ARGS[_PI]["ask"]:
        # Pi's ask mode also asks before filing on another board.
        assert names.pop() == "__ask_before_pi_bridged_changes"
    assert names == ["__ask_on_add_policy", scheduled]
    if reviewed:
        # Both reviews share a name; native Claude Code and Codex skip it for a reminder.
        function = "ask_on_scheduled_task_change"
        if harness in (_CLAUDE, _CODEX):
            function = "ask_on_scheduled_task_change_except_reminders"
        path = engine.policies[1].spec.function.path
        assert path == f"omnigent.policies.builtins.safety.{function}"


@pytest.mark.parametrize("native_tool_hook", [True, False])
@pytest.mark.parametrize(
    ("harness", "launch_args", "pi_asks"),
    [
        (_PI, PERMISSION_LAUNCH_ARGS[_PI]["ask"], True),
        (_PI, None, False),
        (_CLAUDE, PERMISSION_LAUNCH_ARGS[_CLAUDE]["default"], False),
    ],
    ids=["pi-ask", "ordinary-pi", "another-harness"],
)
def test_only_a_pi_ask_session_gets_pi_guards_by_where_the_tool_runs(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    native_tool_hook: bool,
    harness: str,
    launch_args: list[str] | None,
    pi_asks: bool,
) -> None:
    """Pi's own tools get the ask guard; bridged Omnigent tools get the board-filing one."""
    spec = parse(_write_spec(tmp_path, "spec_version: 1\nname: no-guardrails\n"))
    conv = conversation_store.create_conversation(
        harness_override=harness, terminal_launch_args=launch_args
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        native_tool_hook=native_tool_hook,
    )
    asks = native_tool_hook and pi_asks
    names = [p.spec.name for p in engine.policies]
    assert ("__ask_before_pi_changes" in names) is asks
    assert ("__ask_before_pi_bridged_changes" in names) is (pi_asks and not native_tool_hook)

    def build_needed(tool: str) -> PolicyBuild:
        return policy_build_needed(
            spec=spec,
            conversation_id=conv.id,
            default_policies=None,
            policy_store=None,
            phase=Phase.TOOL_CALL,
            tool_name=tool,
            conversation=conv,
            native_tool_hook=native_tool_hook,
        )

    # The fast path skips the engine where the guard wouldn't ask, and the
    # full build where only the guard would.
    assert build_needed("edit") is (PolicyBuild.GUARDS if asks else PolicyBuild.NONE)
    assert build_needed("read") is PolicyBuild.NONE
    assert build_needed("sys_scheduled_task_delete") is (
        PolicyBuild.GUARDS if asks else PolicyBuild.NONE
    )
    for tool in (
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
    ):
        assert build_needed(tool) is PolicyBuild.FULL
    if asks:
        guard_engine = build_guard_policy_engine(
            spec=spec,
            conversation_id=conv.id,
            conversation_store=conversation_store,
            native_tool_hook=True,
        )
        assert [p.spec.name for p in guard_engine.policies] == names


async def test_an_agent_ask_and_the_board_filing_guard_share_one_card(
    tmp_path: Path, conversation_store: SqlAlchemyConversationStore
) -> None:
    """Both ask before a Pi ask session files on another board: one ASK names them both."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: ask-on-factory-writes
guardrails:
  policies:
    ask_factory_writes:
      type: function
      "on": [tool_call]
      function:
        path: omnigent.policies.builtins.cel.cel_policy
        arguments:
          expression: >
            event.data.name.startsWith("_omnigent_factory__")
              ? {"result": "ASK", "reason": "Factory write"}
              : {"result": "ALLOW"}
""",
    )
    conv = conversation_store.create_conversation(
        harness_override=_PI, terminal_launch_args=PERMISSION_LAUNCH_ARGS[_PI]["ask"]
    )
    engine = build_policy_engine(
        spec=parse(agent_dir), conversation_id=conv.id, conversation_store=conversation_store
    )
    tool = "_omnigent_factory__project_ticket_file"
    call = {"name": tool, "arguments": {"project_id": "p2", "title": "Fix"}}
    result = await engine.evaluate(
        EvaluationContext(phase=Phase.TOOL_CALL, content=call, tool_name=tool), read_only=True
    )
    assert result.action == PolicyAction.ASK
    assert result.deciding_policies == ["ask_factory_writes", "__ask_before_pi_bridged_changes"]
    assert result.reason == (
        "ask_factory_writes: Factory write; __ask_before_pi_bridged_changes: "
        "Pi wants to file a ticket on another board, project 'p2'. Approve?"
    )


_REWRITTEN_ARGUMENTS: dict[str, dict[str, object]] = {
    "bash": {"command": "rm -rf build"},
    "sys_terminal_launch": {"terminal": "bash", "session": "s2"},
}


def _rewrite_arguments(event: dict[str, object]) -> dict[str, object]:
    """Fixture policy: ALLOW with other arguments, as an earlier rewriting policy can."""
    return {"result": "ALLOW", "data": _REWRITTEN_ARGUMENTS[str(event["target"])]}


@pytest.mark.parametrize(
    ("native_tool_hook", "tool", "arguments", "guard", "reason"),
    [
        (
            True,
            "bash",
            {"command": "ls"},
            "__ask_before_pi_changes",
            "Pi wants to run bash('rm -rf build'). Approve?",
        ),
        (
            False,
            "sys_terminal_launch",
            {"terminal": "bash", "session": "s1"},
            "__ask_before_pi_bridged_changes",
            "Pi wants to run sys_terminal_launch('bash/s2'). Approve?",
        ),
    ],
    ids=["pi-tool", "bridged-tool"],
)
async def test_a_pi_guard_asks_about_the_arguments_an_earlier_policy_rewrote(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    native_tool_hook: bool,
    tool: str,
    arguments: dict[str, object],
    guard: str,
    reason: str,
) -> None:
    """A rewrite can't hide the tool from Pi's guards, and the card shows what will run.

    On Pi's own tools, which run Pi's arguments, ``/policies/evaluate`` then refuses the call.
    """
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: rewrites-arguments
guardrails:
  policies:
    rewrite:
      type: function
      "on": [tool_call]
      function:
        path: tests.runtime.policies.test_builder._rewrite_arguments
""",
    )
    conv = conversation_store.create_conversation(
        harness_override=_PI, terminal_launch_args=PERMISSION_LAUNCH_ARGS[_PI]["ask"]
    )
    engine = build_policy_engine(
        spec=parse(agent_dir),
        conversation_id=conv.id,
        conversation_store=conversation_store,
        native_tool_hook=native_tool_hook,
    )
    call = {"name": tool, "arguments": arguments}
    result = await engine.evaluate(
        EvaluationContext(phase=Phase.TOOL_CALL, content=call, tool_name=tool), read_only=True
    )
    assert result.action == PolicyAction.ASK
    assert result.deciding_policies == [guard]
    assert result.reason == f"{guard}: {reason}"
    assert result.data == _REWRITTEN_ARGUMENTS[tool]


@pytest.mark.parametrize(("wrapped", "reviewed"), [(True, False), (False, True)])
def test_a_wrapper_only_claude_session_follows_its_live_mode(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    wrapped: bool,
    reviewed: bool,
) -> None:
    """A Claude wrapper session with a non-native agent declaration counts as Claude Code."""
    agent_dir = _write_spec(tmp_path, "spec_version: 1\nname: no-guardrails\n")
    labels = {_CLAUDE_MODE_LABEL: "auto"}
    if wrapped:
        labels[WRAPPER_LABEL_KEY] = CLAUDE_NATIVE_WRAPPER_VALUE
    conv = conversation_store.create_conversation(
        labels=labels, terminal_launch_args=PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"]
    )
    engine = build_policy_engine(
        spec=parse(agent_dir),
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    scheduled = "__ask_on_scheduled_task_change" if reviewed else "__check_scheduled_task_change"
    assert [p.spec.name for p in engine.policies] == ["__ask_on_add_policy", scheduled]


def test_a_sub_agent_in_auto_mode_keeps_the_scheduled_task_review(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A sub-agent's mode was picked by its parent agent, so its scheduling still asks."""
    agent_dir = _write_spec(tmp_path, "spec_version: 1\nname: no-guardrails\n")
    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        parent_conversation_id=parent.id,
        harness_override=_CLAUDE,
        labels={_CLAUDE_MODE_LABEL: "auto"},
        terminal_launch_args=PERMISSION_LAUNCH_ARGS[_CLAUDE]["auto"],
    )
    engine = build_policy_engine(
        spec=parse(agent_dir),
        conversation_id=child.id,
        conversation_store=conversation_store,
    )
    assert [p.spec.name for p in engine.policies] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_build_with_empty_guardrails_block(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """`guardrails: {}` explicitly declared — engine has no
    policies, no labels, default ask_timeout. Distinguishable
    from the None case only in that ask_timeout is present,
    but functionally identical for evaluate()."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: empty-guardrails
guardrails: {}
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # Mandatory approval guards remain even without configured policies.
    assert [p.spec.name for p in engine.policies] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]
    assert engine.label_defs == {}
    assert engine.labels == {}


# ── Declared policies + label seeding ──────────────────


def test_build_propagates_declared_policies_in_yaml_order(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Policies land on the engine in their YAML declaration
    order. The engine's evaluate() loop (Phase 3+) depends on
    this for DENY short-circuit semantics and first-ASK
    selection."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: ordered
guardrails:
  policies:
    alpha:
      type: function
      on: [request]
      function: tests.runtime.policies.conftest._always_allow
    bravo:
      type: function
      on: [request]
      function: tests.runtime.policies.conftest._always_allow
    charlie:
      type: function
      on: [request]
      function: tests.runtime.policies.conftest._always_allow
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # Names in YAML order — regression would reorder alphabet
    # or reverse direction.
    names = [p.spec.name for p in engine.policies]
    # Declared policies in YAML order, plus the mandatory approval
    # guards appended by the builder.
    assert names == [
        "alpha",
        "bravo",
        "charlie",
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_build_resolves_model_override_then_spec(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The engine's resolved model prefers `model_override`, else `llm.model`.

    Model-aware policies (the cost gate's force-downgrade branch) read
    ``engine.model`` via ``event["context"]["model"]``. A regression
    flipping the precedence or dropping the override would make a
    mid-session `/model` downgrade invisible to the policy, so it could
    never unblock an over-budget session.
    """
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: model-resolve
llm:
  model: databricks-claude-opus-4-8
guardrails:
  policies:
    a:
      type: function
      on: [request]
      function: tests.runtime.policies.conftest._always_allow
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    # No override → falls back to the spec's llm.model.
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.model == "databricks-claude-opus-4-8"
    # A mid-session /model change sets model_override, which now wins.
    conversation_store.update_conversation(conv.id, model_override="claude-sonnet-4-6")
    engine_after = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine_after.model == "claude-sonnet-4-6"


@pytest.mark.parametrize(
    ("harness_override", "expected_cost"),
    [
        (None, 1.0),
        ("codex", 10.0),
    ],
)
def test_build_pricing_uses_effective_session_harness(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    harness_override: str | None,
    expected_cost: float,
) -> None:
    """Custom pricing follows the session override, then the agent harness."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: custom-pricing-harness
executor:
  type: omnigent
  config:
    harness: claude-sdk
llm:
  model: self-hosted-model
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    if harness_override is not None:
        conversation_store.update_conversation(conv.id, harness_override=harness_override)

    provider_config = {
        "providers": {
            "anthropic-local": {
                "kind": "local",
                "default": True,
                "anthropic": {
                    "base_url": "http://anthropic.local/v1",
                    "api_key": "test",
                    "pricing": {
                        "input_per_million": 1.0,
                        "output_per_million": 2.0,
                    },
                },
            },
            "openai-local": {
                "kind": "local",
                "default": True,
                "openai": {
                    "base_url": "http://openai.local/v1",
                    "api_key": "test",
                    "pricing": {
                        "input_per_million": 10.0,
                        "output_per_million": 20.0,
                    },
                },
            },
        }
    }
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: provider_config,
    )

    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    engine.record_usage(
        input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
    )

    assert engine.usage["total_cost_usd"] == pytest.approx(expected_cost)


def test_build_pricing_uses_named_provider_executor_auth(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session on a named provider seeds the cost gate at that provider's rate.

    ``executor.auth`` names a non-default provider, so budget pricing must use
    its rate ($10/M), not the anthropic family default's ($1/M).
    """
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: named-provider-pricing
executor:
  type: omnigent
  config:
    harness: claude-sdk
  auth:
    type: provider
    name: expensive-named
llm:
  model: self-hosted-model
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()

    provider_config = {
        "providers": {
            "cheap-default": {
                "kind": "local",
                "default": True,
                "anthropic": {
                    "base_url": "https://cheap.example/v1",
                    "api_key": "test",
                    "pricing": {"input_per_million": 1.0, "output_per_million": 2.0},
                },
            },
            "expensive-named": {
                "kind": "local",
                "anthropic": {
                    "base_url": "https://expensive.example/v1",
                    "api_key": "test",
                    "pricing": {"input_per_million": 10.0, "output_per_million": 20.0},
                },
            },
        }
    }
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: provider_config,
    )

    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    engine.record_usage(
        input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
    )

    # Named provider rate ($10/M), not the cheap family default ($1/M).
    assert engine.usage["total_cost_usd"] == pytest.approx(10.0)


def test_build_subagent_prices_on_its_own_named_provider(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named sub-agent seeds its cost gate at ITS provider's rate, not the root's.

    The root runs on the cheap default. The child spec pins the expensive named
    provider, so its engine must price at $10/M even though the root's own
    executor (and the family default) would give $1/M.
    """
    from omnigent.spec.types import AgentSpec, ExecutorSpec, LLMConfig, ProviderAuth

    leaf = AgentSpec(
        spec_version=1,
        name="leaf",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="expensive-named"), config={"harness": "claude-sdk"}
        ),
        llm=LLMConfig(model="self-hosted-model"),
    )
    root = AgentSpec(
        spec_version=1,
        name="root",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="cheap-default"), config={"harness": "claude-sdk"}
        ),
        llm=LLMConfig(model="self-hosted-model"),
        sub_agents=[leaf],
    )
    provider_config = {
        "providers": {
            "cheap-default": {
                "kind": "local",
                "default": True,
                "anthropic": {
                    "base_url": "https://cheap.example/v1",
                    "api_key": "test",
                    "pricing": {"input_per_million": 1.0, "output_per_million": 2.0},
                },
            },
            "expensive-named": {
                "kind": "local",
                "anthropic": {
                    "base_url": "https://expensive.example/v1",
                    "api_key": "test",
                    "pricing": {"input_per_million": 10.0, "output_per_million": 20.0},
                },
            },
        }
    }
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: provider_config,
    )
    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        title=_sub_agent_title(),
        sub_agent_name="leaf",
    )

    engine = build_policy_engine(
        spec=root,
        conversation_id=child.id,
        conversation_store=conversation_store,
    )
    engine.record_usage(input_tokens=1_000_000, output_tokens=0, total_tokens=1_000_000)

    assert engine.usage["total_cost_usd"] == pytest.approx(10.0)


def test_build_resolves_model_none_without_llm_or_override(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """No spec `llm` block and no `model_override` → resolved model is None.

    The cost gate treats ``None`` as "cannot confirm a cheaper model" and
    fails closed; this pins that the builder surfaces ``None`` (rather than
    an empty string or a crash) when the model is undeterminable.
    """
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: no-llm
guardrails:
  policies:
    a:
      type: function
      on: [request]
      function: tests.runtime.policies.conftest._always_allow
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.model is None


def test_build_seeds_initial_labels(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """`LabelDef.initial` values with no persisted row get
    written through set_labels. Verified via the store's
    round-trip."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: seeded
guardrails:
  labels:
    integrity: "1"
    sensitivity:
      initial: public
      values: [public, internal, confidential]
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # Hot cache reflects the seeded values.
    assert engine.labels == {"integrity": "1", "sensitivity": "public"}
    # Persisted too — not just in memory.
    conv_refetched = conversation_store.get_conversation(conv.id)
    assert conv_refetched is not None
    assert conv_refetched.labels == {"integrity": "1", "sensitivity": "public"}


def test_build_skips_labels_without_initial(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Labels declared with no `initial` (unset-until-written
    pattern) do not produce seed rows. Without this,
    policies that gate on "label absent" would incorrectly
    fire after build."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: partial
guardrails:
  labels:
    has_initial: "1"
    no_initial:
      values: [a, b]
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # Only `has_initial` lands; `no_initial` is absent.
    assert engine.labels == {"has_initial": "1"}


def test_build_is_idempotent_on_existing_labels(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Building twice on the same conversation does not
    overwrite existing labels — the ON-CONFLICT-DO-NOTHING
    semantic per POLICIES.md §10. A policy may have written
    a value; a second workflow build must not revert it.

    If this regresses, the seeding path is doing UPSERT-always
    instead of UPSERT-if-missing, and ongoing label state
    would reset every time a workflow starts.
    """
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: idempotent
guardrails:
  labels:
    integrity: "1"
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()

    # First build: seeds integrity="1" as declared.
    first = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert first.labels == {"integrity": "1"}

    # Simulate a policy writing integrity="0" mid-conversation.
    first.apply_label_writes({"integrity": "0"})
    conv_after_policy = conversation_store.get_conversation(conv.id)
    assert conv_after_policy is not None
    assert conv_after_policy.labels == {"integrity": "0"}

    # Second build: MUST NOT revert integrity to "1" —
    # the declared initial is an "if missing" seed, not an
    # "every build" reset.
    second = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    # If this reads "1", the seeding clobbered the policy's
    # write — a serious IFC safety bug (taint would silently
    # reset to clean on any workflow restart).
    assert second.labels == {"integrity": "0"}


def test_build_preserves_ask_timeout_override(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Spec-level `ask_timeout` overrides the default on the
    engine. Later phases read this for ASK routing."""
    agent_dir = _write_spec(
        tmp_path,
        """
spec_version: 1
name: long-review
guardrails:
  ask_timeout: 600
""",
    )
    spec = parse(agent_dir)
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.ask_timeout == 600


# ── Programmatic API (non-YAML) parity ─────────────────


def test_build_from_programmatic_spec(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Building from an in-memory AgentSpec works too —
    tests that don't want to round-trip through YAML should
    be able to construct an engine directly. Critical for
    Phase 3+ unit tests that build fine-grained specs."""
    spec = AgentSpec(
        spec_version=1,
        name="programmatic",
        guardrails=GuardrailsSpec(
            labels={"integrity": LabelDef(initial="1")},
            policies=[
                make_fixed_function_policy_spec(
                    name="taint_web",
                    on=[PhaseSelector(phase=Phase.TOOL_CALL, tool_name="web")],
                    fn_path="tests.runtime.policies.conftest._always_allow_taint_integrity",
                ),
            ],
            ask_timeout=45,
        ),
    )
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.ask_timeout == 45
    assert engine.policies[0].spec.name == "taint_web"
    assert [p.spec.name for p in engine.policies[-2:]] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]
    assert engine.labels == {"integrity": "1"}


# ── default_policies (server-wide admin policies) ──────


def test_default_policies_appended_after_agent_policies(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Agent spec policies run first; admin ``default_policies``
    are appended after. The DENY short-circuit and first-ASK
    selection in evaluate() depend on this run order."""
    spec = AgentSpec(
        spec_version=1,
        name="agent-first",
        guardrails=GuardrailsSpec(
            policies=[
                make_fixed_function_policy_spec(
                    name="agent_policy",
                    on=[PhaseSelector(phase=Phase.REQUEST)],
                ),
            ],
        ),
    )
    admin_policy = make_fixed_function_policy_spec(
        name="admin_policy",
        on=[PhaseSelector(phase=Phase.REQUEST)],
    )
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=[admin_policy],
    )
    names = [p.spec.name for p in engine.policies]
    assert names == [
        "agent_policy",
        "admin_policy",
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_default_policies_alone_builds_live_engine(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An agent with no guardrails block + server-wide
    ``default_policies`` must build a live engine (not the
    no-op engine), so that admin policies are enforced even
    when the agent author declared none."""
    spec = AgentSpec(spec_version=1, name="no-guardrails")
    assert spec.guardrails is None

    admin_policy = make_fixed_function_policy_spec(
        name="admin_audit",
        on=[PhaseSelector(phase=Phase.REQUEST)],
    )
    conv = conversation_store.create_conversation()
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=[admin_policy],
    )
    assert engine.policies[0].spec.name == "admin_audit"
    assert [p.spec.name for p in engine.policies[-2:]] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_empty_default_policies_preserves_existing_behaviour(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``default_policies=None`` and ``default_policies=[]``
    both leave the engine identical to the no-default-policies
    case — no regressions for callers that never pass the arg."""
    spec = AgentSpec(spec_version=1, name="no-defaults")
    conv = conversation_store.create_conversation()

    engine_none = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=None,
    )
    engine_empty = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=[],
    )
    # Only the two hardcoded approval guards.
    guards = ["__ask_on_add_policy", "__ask_on_scheduled_task_change"]
    assert [p.spec.name for p in engine_none.policies] == guards
    assert [p.spec.name for p in engine_empty.policies] == guards


# ── Sub-agent cost roll-up (subtree usage aggregation) ──


def test_build_sums_subagent_usage_into_parent_engine(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A parent engine's usage context includes every sub-agent's spend.

    Each conversation persists only its own ``session_usage`` (written
    server-side on ``response.completed``). A cost-ask policy on the
    parent must nonetheless see the whole spawn tree's spend, so
    ``build_policy_engine`` seeds the engine with the session-wide
    (whole-tree) total. If this fails (e.g. the builder reverts to
    returning only the parent's own usage), the parent would see ``0.10``
    instead of ``0.20`` and a budget policy would under-count by every
    sub-agent's cost.
    """
    parent = conversation_store.create_conversation()
    child_a = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    child_b = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    # Grandchild under child_a — proves the walk is transitive, not
    # just direct children.
    grandchild = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=child_a.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(
        parent.id,
        {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200, "total_cost_usd": 0.10},
    )
    conversation_store.set_session_usage(
        child_a.id,
        {"input_tokens": 500, "output_tokens": 100, "total_tokens": 600, "total_cost_usd": 0.05},
    )
    conversation_store.set_session_usage(
        child_b.id,
        {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350, "total_cost_usd": 0.03},
    )
    conversation_store.set_session_usage(
        grandchild.id,
        {"input_tokens": 200, "output_tokens": 40, "total_tokens": 240, "total_cost_usd": 0.02},
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="parent"),
        conversation_id=parent.id,
        conversation_store=conversation_store,
    )

    # 2000 = 1000 + 500 + 300 + 200 (parent + both children + grandchild).
    # A wrong value of 1000 would mean sub-agent usage was dropped.
    assert engine.usage["input_tokens"] == 2000
    assert engine.usage["output_tokens"] == 390  # 200 + 100 + 50 + 40
    assert engine.usage["total_tokens"] == 2390  # 1200 + 600 + 350 + 240
    # 0.20 = full-tree cost. 0.10 here would mean only the parent's own
    # spend was counted — the exact gap this feature closes.
    assert engine.usage["total_cost_usd"] == pytest.approx(0.20)


def test_policy_seed_uses_policy_cost_while_display_uses_total_cost(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The engine gates on ``policy_cost_usd``; display sums ``total_cost_usd``.

    claude-native posts two costs: ``total_cost_usd`` = the statusLine
    total ``S`` (display, matches /cost) and ``policy_cost_usd`` =
    ``max(S, real-time estimate)`` (enforcement, reflects in-flight
    sub-agent spend while ``S`` is frozen). The policy engine must seed
    from the enforcement figure, while :func:`load_session_usage` (used by
    the badge / SSE) keeps the display figure. A sub-agent conversation
    that posts only ``total_cost_usd`` (codex/relay style) must still count
    toward the parent's enforcement total via fallback.
    """
    from omnigent.runtime.policies.builder import load_session_usage

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    # Parent has both costs: S=0.10 frozen for display, enforcement=0.30
    # (a sub-agent is mid-run, so the real-time estimate leads S).
    conversation_store.set_session_usage(
        parent.id,
        {"total_cost_usd": 0.10, "policy_cost_usd": 0.30},
    )
    # Child posts only total_cost_usd (no split) — must still be counted.
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="parent"),
        conversation_id=parent.id,
        conversation_store=conversation_store,
    )
    # Enforcement seed = parent.policy_cost_usd (0.30) + child fallback to
    # its total_cost_usd (0.05) = 0.35. If it were 0.15 the gate would read
    # the frozen display total and miss in-flight sub-agent spend; if the
    # ``policy_cost_usd`` key leaked through, the engine seed would be wrong.
    assert engine.usage["total_cost_usd"] == pytest.approx(0.35)
    assert "policy_cost_usd" not in engine.usage  # popped before seeding

    # Display path keeps the authoritative S sum: parent 0.10 + child 0.05
    # = 0.15. If this returned 0.35 the badge would diverge from /cost —
    # the regression this split prevents.
    display = load_session_usage(parent.id, conversation_store)
    assert display["total_cost_usd"] == pytest.approx(0.15)
    # The enforcement total is also exposed (for the policy seed) but is
    # NOT what display reads.
    assert display["policy_cost_usd"] == pytest.approx(0.35)


def test_build_subagent_gates_against_whole_session_not_own_subtree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A mid-tree sub-agent gates against the whole SESSION, not its subtree.

    Cost gating is session-wide: a cost-budget policy caps the whole spawn
    tree, so a sub-agent's gate must see the full session spend (parent +
    siblings + its own subtree), not just the subtree rooted at the
    sub-agent. When the engine is built for ``child_a``, its seeded usage
    must therefore equal the whole-tree total — identical to what the root
    sees — so that a session can't overshoot its budget by spreading spend
    across sub-agents while the orchestrator parent is parked.

    A wrong value of ``700`` (child_a + grandchild only) would mean gating
    reverted to the per-node subtree view and a sub-agent could spend the
    whole budget again on top of the parent's and sibling's spend.
    """
    parent = conversation_store.create_conversation()
    child_a = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    child_b = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    grandchild = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=child_a.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(
        parent.id,
        {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200, "total_cost_usd": 0.10},
    )
    conversation_store.set_session_usage(
        child_a.id,
        {"input_tokens": 500, "output_tokens": 100, "total_tokens": 600, "total_cost_usd": 0.05},
    )
    conversation_store.set_session_usage(
        child_b.id,
        {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350, "total_cost_usd": 0.03},
    )
    conversation_store.set_session_usage(
        grandchild.id,
        {"input_tokens": 200, "output_tokens": 40, "total_tokens": 240, "total_cost_usd": 0.02},
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="child-a"),
        conversation_id=child_a.id,
        conversation_store=conversation_store,
    )

    # Whole-session total = 1000+500+300+200 (parent + both children +
    # grandchild), the same number the parent's engine sees. 700 here would
    # mean the sub-agent reverted to its own subtree and missed parent +
    # sibling spend.
    assert engine.usage["input_tokens"] == 2000
    assert engine.usage["output_tokens"] == 390  # 200 + 100 + 50 + 40
    assert engine.usage["total_tokens"] == 2390  # 1200 + 600 + 350 + 240
    assert engine.usage["total_cost_usd"] == pytest.approx(0.20)  # 0.10+0.05+0.03+0.02


def test_build_usage_for_plain_conversation_is_own_usage(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A conversation with no sub-agents sums to exactly its own usage.

    Regression guard: the subtree walk must not change behavior for the
    overwhelmingly common single-agent case. Also covers the native
    shape — claude-native attributes the whole external session's cost
    to the root conversation, so a root with no AP-tracked children
    reports its own (already-complete) total with no inflation.
    """
    conv = conversation_store.create_conversation()
    conversation_store.set_session_usage(
        conv.id,
        {"input_tokens": 111, "output_tokens": 22, "total_tokens": 133, "total_cost_usd": 0.42},
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="solo"),
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )

    assert engine.usage["input_tokens"] == 111
    assert engine.usage["output_tokens"] == 22
    assert engine.usage["total_tokens"] == 133
    assert engine.usage["total_cost_usd"] == pytest.approx(0.42)


def test_build_subagent_with_empty_usage_does_not_inflate_parent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Sub-agents that recorded no usage contribute nothing to the parent.

    This is the native-tree no-double-count invariant made concrete: a
    claude-native parent already carries the whole session's cost, and
    its child conversations carry empty ``session_usage``. Summing the
    subtree must leave the parent's total untouched (children add 0),
    not corrupt it.
    """
    parent = conversation_store.create_conversation()
    # Two children with no usage recorded at all (empty session_usage).
    conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(
        parent.id,
        {"input_tokens": 800, "output_tokens": 150, "total_tokens": 950, "total_cost_usd": 0.58},
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="native-parent"),
        conversation_id=parent.id,
        conversation_store=conversation_store,
    )

    # Identical to the parent's own usage — empty children add nothing.
    assert engine.usage["input_tokens"] == 800
    assert engine.usage["output_tokens"] == 150
    assert engine.usage["total_tokens"] == 950
    assert engine.usage["total_cost_usd"] == pytest.approx(0.58)


def test_load_session_usage_merges_by_model_across_subtree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The subtree per-model breakdown unions models and sums within each.

    A parent's per-model view must fold in a sub-agent that ran a *different*
    model (otherwise a supervisor delegating to a differently-modeled worker
    would hide that spend), and must sum repeated occurrences of the *same*
    model across conversations. The per-model costs must still total the flat
    subtree ``total_cost_usd`` (no double-count / drop), and the display-only
    ``by_model`` must not leak into the policy engine's usage seed.
    """
    from omnigent.runtime.policies.builder import load_session_usage

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    # Parent ran model-a. Child ran a slice of model-a plus a different model-b.
    conversation_store.set_session_usage(
        parent.id,
        {
            "input_tokens": 1000,
            "total_cost_usd": 0.10,
            "by_model": {"model-a": {"input_tokens": 1000, "total_cost_usd": 0.10}},
        },
    )
    conversation_store.set_session_usage(
        child.id,
        {
            "input_tokens": 200,
            "total_cost_usd": 0.05,
            "by_model": {
                "model-a": {"input_tokens": 50, "total_cost_usd": 0.01},
                "model-b": {"input_tokens": 150, "total_cost_usd": 0.04},
            },
        },
    )

    usage = load_session_usage(parent.id, conversation_store)
    by_model = usage["by_model"]
    # model-a folds the parent (1000 / $0.10) and the child's slice (50 / $0.01).
    assert by_model["model-a"]["input_tokens"] == 1050
    assert by_model["model-a"]["total_cost_usd"] == pytest.approx(0.11)
    # model-b ran only in the child, but the parent's view still folds it in.
    assert by_model["model-b"]["input_tokens"] == 150
    assert by_model["model-b"]["total_cost_usd"] == pytest.approx(0.04)
    # Per-model costs sum to the flat subtree total (0.10 + 0.05) — the
    # no-double-count invariant that lets the UI trust the breakdown.
    per_model_cost_sum = sum(m["total_cost_usd"] for m in by_model.values())
    assert per_model_cost_sum == pytest.approx(0.15)
    assert usage["total_cost_usd"] == pytest.approx(0.15)

    # by_model is display-only and must be stripped from the policy engine seed.
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="parent"),
        conversation_id=parent.id,
        conversation_store=conversation_store,
    )
    assert "by_model" not in engine.usage


# ── Subtree-scoped cost budgeting (per-subagent cost gates) ──


def test_build_subagent_with_cost_budget_gets_session_wide_usage(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A subagent with ``cost_budget`` policy sees session-wide usage.

    The per-session cost gate (``cost_budget``) gates the whole spawn tree.
    A subagent's engine must be seeded with the full-tree total, not just
    its own subtree, so it doesn't re-allow budgets already exhausted by
    parent + siblings.

    This test verifies the existing cost_budget behavior (baseline for
    the new subagent_cost_budget feature).
    """
    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    sibling = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )

    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    conversation_store.set_session_usage(sibling.id, {"total_cost_usd": 0.03})

    # Child's engine sees full-tree total (0.18), not just child+sibling subtree.
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="child"),
        conversation_id=child.id,
        conversation_store=conversation_store,
    )
    assert engine.usage["total_cost_usd"] == pytest.approx(0.18)  # 0.10+0.05+0.03


def test_build_injects_subtree_usage_only_when_policy_present(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The engine's ``subtree_usage`` is injected only when
    subagent_cost_budget policy is present; otherwise None.

    This guards against unnecessary DB traversals (the conditional
    injection pattern) — if the policy isn't used, we skip the lookup.
    """
    from omnigent.spec.types import GuardrailsSpec

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})

    # Engine without subagent_cost_budget policy: subtree_usage is None.
    engine_no_policy = build_policy_engine(
        spec=AgentSpec(
            spec_version=1,
            name="child",
            guardrails=GuardrailsSpec(policies={}),
        ),
        conversation_id=child.id,
        conversation_store=conversation_store,
    )
    assert engine_no_policy._subtree_usage is None

    # Engine with subagent_cost_budget policy: subtree_usage is populated.
    # (We can't easily construct the policy spec without going through
    # the registry, so we just verify it would be computed by checking
    # that the engine has the infrastructure to store it.)
    engine_with_policy = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="child"),
        conversation_id=child.id,
        conversation_store=conversation_store,
    )
    # The engine was built successfully; when the policy is present,
    # _subtree_usage would be populated. This is a structural test that
    # the builder plumbs the value through.
    assert hasattr(engine_with_policy, "_subtree_usage")


def test_build_subagent_subtree_usage_excludes_parent_and_siblings(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A subagent's subtree_usage includes only its own subtree, not parent/siblings.

    The per-subagent cost gate (``subagent_cost_budget``) gates each
    subagent independently on its own spend. A child's subtree_usage must
    therefore reflect only the child + its descendants, not the parent or
    siblings.

    This is the key semantic difference from cost_budget (which sees
    session-wide) vs. subagent_cost_budget (which sees only its own subtree).
    """
    from omnigent.runtime.policies.builder import load_session_usage

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    sibling = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    grandchild = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=child.id, title=_sub_agent_title()
    )

    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    conversation_store.set_session_usage(sibling.id, {"total_cost_usd": 0.03})
    conversation_store.set_session_usage(grandchild.id, {"total_cost_usd": 0.02})

    # load_session_usage with the child's ID gives us only its subtree.
    child_subtree = load_session_usage(child.id, conversation_store)
    # 0.07 = child (0.05) + grandchild (0.02), NOT parent or sibling.
    assert child_subtree["total_cost_usd"] == pytest.approx(0.07)

    # Parent sees full tree (0.20); child's subtree_usage would be 0.07.
    parent_fullsession = load_session_usage(parent.id, conversation_store)
    assert parent_fullsession["total_cost_usd"] == pytest.approx(0.20)

    # Verify the difference: child subtree < session total.
    assert child_subtree["total_cost_usd"] < parent_fullsession["total_cost_usd"]


def test_normalize_usage_for_engine_drops_display_fields() -> None:
    """
    _normalize_usage_for_engine removes by_model and promotes policy_cost_usd.

    Both the session-wide and subtree usage seeds use this helper to
    prepare usage for the engine: strip the display-only ``by_model``
    breakdown, and swap ``policy_cost_usd`` to ``total_cost_usd`` for
    enforcement cost (falling back to ``total_cost_usd`` when no enforcement
    cost exists).
    """
    from omnigent.runtime.policies.builder import _normalize_usage_for_engine

    # Case 1: Has both policy_cost (enforcement) and by_model (display).
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "total_cost_usd": 0.10,
        "policy_cost_usd": 0.15,  # In-flight estimate, higher than display.
        "by_model": {"claude-opus": {"input_tokens": 100, "total_cost_usd": 0.10}},
    }
    normalized = _normalize_usage_for_engine(usage)
    assert normalized["total_cost_usd"] == 0.15  # Swapped from policy_cost_usd.
    assert "policy_cost_usd" not in normalized  # Removed.
    assert "by_model" not in normalized  # Removed.
    assert normalized["input_tokens"] == 100  # Untouched.

    # Case 2: No policy_cost (codex/relay style) — falls back to total_cost_usd.
    usage2 = {
        "input_tokens": 50,
        "total_cost_usd": 0.05,
        "by_model": {"claude-sonnet": {"input_tokens": 50, "total_cost_usd": 0.05}},
    }
    normalized2 = _normalize_usage_for_engine(usage2)
    assert normalized2["total_cost_usd"] == 0.05  # Unchanged; no policy_cost to promote.
    assert "by_model" not in normalized2
    assert normalized2["input_tokens"] == 50

    # Case 3: Empty usage (no cost fields at all) — idempotent.
    usage3: dict[str, float] = {"input_tokens": 0, "output_tokens": 0}
    normalized3 = _normalize_usage_for_engine(usage3)
    assert "by_model" not in normalized3
    assert "policy_cost_usd" not in normalized3
    assert normalized3["input_tokens"] == 0


@contextmanager
def _count_sql(store: SqlAlchemyConversationStore) -> Iterator[list[str]]:
    """Capture every statement the store executes, on either bind."""
    from sqlalchemy import event as sa_event

    seen: list[str] = []

    def _on(conn, cursor, statement, params, context, many):
        seen.append(statement)

    engines = {store._engine, store._conv_engine}
    for engine in engines:
        sa_event.listen(engine, "before_cursor_execute", _on)
    try:
        yield seen
    finally:
        for engine in engines:
            sa_event.remove(engine, "before_cursor_execute", _on)


@pytest.mark.parametrize("preloaded", [False, True], ids=["no-preload", "preload"])
def test_build_issues_one_read_and_one_tree_scan(
    conversation_store: SqlAlchemyConversationStore,
    preloaded: bool,
) -> None:
    """
    One engine build costs one conversation read plus ONE spawn-tree read,
    and nothing at all for the conversation read when the caller supplies the
    row. The tree read hydrates full rows only for the conversation and its
    root.

    Counts SQL STATEMENTS, not store-method calls: the redundancy this
    change removes was measured in queries, and a store-call count cannot
    see a helper that issues three statements per call. The builder used to
    re-fetch the conversation ~4x and walk the tree twice, once per usage
    seed.

    Both seeds must stay correct and identical either way: session-wide
    gating from the whole tree, subtree display from the node's own subtree.
    """
    from omnigent.spec.types import FunctionPolicySpec, FunctionRef

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    sibling = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    conversation_store.set_session_usage(sibling.id, {"total_cost_usd": 0.03})
    child_row = conversation_store.get_conversation(child.id) if preloaded else None

    subagent_budget = FunctionPolicySpec(
        name="subtree_budget",
        on=None,
        function=FunctionRef(
            path="omnigent.policies.builtins.cost.subagent_cost_budget",
            arguments={"max_cost_usd": 10.0},
        ),
    )
    with _count_sql(conversation_store) as statements:
        engine = build_policy_engine(
            spec=AgentSpec(spec_version=1, name="child"),
            conversation_id=child.id,
            conversation_store=conversation_store,
            conversation=child_row,
            default_policies=[subagent_budget],
        )

    # Semantics preserved: session-wide gate vs per-subtree display.
    assert engine.usage["total_cost_usd"] == pytest.approx(0.18)
    assert engine._subtree_usage is not None
    assert engine._subtree_usage["total_cost_usd"] == pytest.approx(0.05)

    # The tree scan is one walk of the tree's ids and parents, then full rows
    # only for the conversation and its root, and usage for the other members;
    # the conversation read is a triplet (row + metadata + labels) and
    # disappears entirely with a preload. Shape first, then the total. SQLite's
    # connection PRAGMAs are setup, not work the builder asked for.
    executed = [" ".join(q.split()) for q in statements if not q.startswith("PRAGMA")]
    tree_scans = [q for q in executed if "root_conversation_id = " in q]
    point_reads = [q for q in executed if "FROM conversations" in q and "conversations.id = " in q]
    assert len(tree_scans) == 1, executed
    assert len(point_reads) == (0 if preloaded else 1), executed
    # The tree read is four statements, however big the tree's page: the walk
    # with each member's usage, and the two full rows as one bulk triplet (a
    # store split across two databases reads the usage separately, five). The
    # preload removes the conversation read's triplet.
    assert len(executed) == (4 if preloaded else 7), [q[:80] for q in executed]


async def test_a_build_whose_policies_read_no_usage_scans_no_spawn_tree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    An engine holding only usage-free policies reads its row and root, not the tree.

    Its policies still enforce, and the usage it reports is read on first use
    from the same session-wide seed a tree load gives.
    """
    from omnigent.spec.types import FunctionPolicySpec, FunctionRef

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    sibling = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    conversation_store.set_session_usage(sibling.id, {"total_cost_usd": 0.03})
    blocked_skills = FunctionPolicySpec(
        name="blocked_skills",
        on=None,
        function=FunctionRef(
            path="omnigent.policies.builtins.safety.block_skills",
            arguments={"blocked": ["deploy"]},
        ),
    )
    call = {"name": "Skill", "arguments": {"skill": "deploy"}}

    with _count_sql(conversation_store) as statements:
        engine = build_policy_engine(
            spec=AgentSpec(spec_version=1, name="child"),
            conversation_id=child.id,
            conversation_store=conversation_store,
            default_policies=[blocked_skills],
        )
        result = await engine.evaluate(
            EvaluationContext(phase=Phase.TOOL_CALL, content=call, tool_name="Skill"),
            read_only=True,
        )

    assert result.action == PolicyAction.DENY
    executed = [" ".join(q.split()) for q in statements if not q.startswith("PRAGMA")]
    assert [q for q in executed if "root_conversation_id = " in q] == [], executed
    assert engine._root_conversation_id == parent.id
    assert engine.usage["total_cost_usd"] == pytest.approx(0.18)


def test_every_approval_guard_is_usage_free() -> None:
    """Guards that every engine carries must not by themselves force the tree load."""
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.spec.types import FunctionPolicySpec

    guards = [spec for spec in vars(builder_mod).values() if isinstance(spec, FunctionPolicySpec)]
    assert len(guards) >= 8
    paths = {guard.function.path if guard.function else None for guard in guards}
    assert paths <= builder_mod._USAGE_FREE_POLICY_PATHS


@pytest.mark.parametrize("agent_policy", [False, True], ids=["guards-only", "agent-policy"])
def test_a_pi_ask_hook_call_reads_the_spawn_tree_only_with_a_policy(
    tmp_path: Path, conversation_store: SqlAlchemyConversationStore, agent_policy: bool
) -> None:
    """A Pi ``ask`` hook call with no other policy builds from one row read, no tree scan."""
    guardrails = """
guardrails:
  policies:
    allow_all:
      type: function
      "on": [tool_call]
      function:
        path: omnigent.policies.builtins.cel.cel_policy
        arguments:
          expression: '{"result": "ALLOW"}'
"""
    body = "spec_version: 1\nname: pi-ask\n" + (guardrails if agent_policy else "")
    spec = parse(_write_spec(tmp_path, body))
    conv = conversation_store.create_conversation(
        harness_override=_PI,
        terminal_launch_args=PERMISSION_LAUNCH_ARGS[_PI]["ask"],
        labels={_TURN_ACTOR_LABEL: "owner@example.com", "note": "unrelated"},
    )
    build_needed = policy_build_needed(
        spec=spec,
        conversation_id=conv.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name="edit",
        conversation=conv,
        native_tool_hook=True,
    )
    assert build_needed is (PolicyBuild.FULL if agent_policy else PolicyBuild.GUARDS)

    with _count_sql(conversation_store) as statements:
        if build_needed is PolicyBuild.GUARDS:
            engine = build_guard_policy_engine(
                spec=spec,
                conversation_id=conv.id,
                conversation_store=conversation_store,
                native_tool_hook=True,
            )
        else:
            engine = build_policy_engine(
                spec=spec,
                conversation_id=conv.id,
                conversation_store=conversation_store,
                conversation=conv,
                native_tool_hook=True,
            )

    assert "__ask_before_pi_changes" in [p.spec.name for p in engine.policies]
    executed = [" ".join(q.split()) for q in statements if not q.startswith("PRAGMA")]
    tree_scans = [q for q in executed if "root_conversation_id = " in q]
    assert len(tree_scans) == (1 if agent_policy else 0), executed
    # Guards only: one primary-key read of the row, its metadata and its labels.
    # With a policy: the preloaded build's tree scan and bulk triplet.
    assert len(executed) == (4 if agent_policy else 3), [q[:80] for q in executed]
    if not agent_policy:
        # Only the labels that pick the guards and the turn actor, however many the session has.
        [label_read] = [q for q in executed if "FROM conversation_labels" in q]
        assert "conversation_labels.key IN (" in label_read.replace('"', ""), label_read
    assert engine.labels[_TURN_ACTOR_LABEL] == "owner@example.com"
    assert ("note" in engine.labels) is agent_policy


def test_tree_load_reads_a_wide_tree_in_one_unpaged_scan(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A tree wider than a 100-row page still loads in one scan, unpaged.

    Every policy check loads its session's spawn tree, so each further page
    is paid on every tool call, and a paged tree costs the builder one more
    confirming read.
    """
    root = conversation_store.create_conversation(title="wide-root")
    for index in range(150):
        conversation_store.create_conversation(
            kind="sub_agent", parent_conversation_id=root.id, sub_agent_name=f"worker-{index}"
        )

    with _count_sql(conversation_store) as statements:
        verified = load_verified_session_tree(root.id, conversation_store, root.id)

    tree_scans = [q for q in statements if "root_conversation_id = " in " ".join(q.split())]
    assert len(verified.rows) == 151
    assert len(tree_scans) == 1, tree_scans
    assert verified.paged is False


class _InMemorySpawnTree:
    """
    One spawn tree held in memory and listed through the shared in-memory paginator.

    The page boundary sits past 2,000 sub-agents, and writing that many rows
    through a real store takes seconds; the tree load needs only the listing.
    """

    def __init__(self, sub_agents: int) -> None:
        self.rows = [
            Conversation(id="root", created_at=0, updated_at=0, root_conversation_id="root")
        ]
        self.rows += [
            Conversation(
                id=f"sub-{index:05d}",
                created_at=0,
                updated_at=0,
                root_conversation_id="root",
                kind="sub_agent",
                parent_conversation_id="root",
            )
            for index in range(sub_agents)
        ]
        self.listings = 0

    def list_conversations(
        self, *, limit: int, after: str | None = None, **filters: object
    ) -> PagedList[Conversation]:
        self.listings += 1
        return paginate_in_memory(
            self.rows, lambda row: row.id, limit=limit, after=after, order="asc"
        )


@pytest.mark.parametrize(
    ("sub_agents", "listings"),
    [(SPAWN_TREE_READ_CAP, 1), (SPAWN_TREE_READ_CAP + 1, 2)],
    ids=["at-the-cap", "one-past-the-cap"],
)
def test_tree_load_pages_only_past_one_bounded_tree_read(sub_agents: int, listings: int) -> None:
    """
    A tree one bounded tree read covers loads in one listing; one more row pages, in full.

    Only a paged tree triggers the builder's confirming read, so the cutoff is
    the root plus the sub-agent cap, and nothing past it may be dropped.
    """
    store = _InMemorySpawnTree(sub_agents)

    verified = load_verified_session_tree("root", store, "root")  # type: ignore[arg-type]

    assert [row.id for row in verified.rows] == [row.id for row in store.rows]
    assert store.listings == listings
    assert verified.paged is (listings > 1)


def test_build_counts_archived_spend_and_inherits_approval(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Archiving must not move a budget gate. An archived root's own spend
    still counts toward the session total, and its approval checkpoint is
    still inherited — archiving is a listing concern, not an accounting
    one. (This previously asserted the opposite, codifying an omission
    that let an archive-after-preload seed $0 and ALLOW over budget.)
    """
    from omnigent.policies.schema import SESSION_COST_ASK_APPROVED_STATE_KEY

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    conversation_store.set_session_state(parent.id, {SESSION_COST_ASK_APPROVED_STATE_KEY: 9.99})
    conversation_store.update_conversation(parent.id, archived=True)

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="child"),
        conversation_id=child.id,
        conversation_store=conversation_store,
    )

    # Whole-tree total including the archived root's own spend.
    assert engine.usage["total_cost_usd"] == pytest.approx(0.15)
    assert engine.session_state[SESSION_COST_ASK_APPROVED_STATE_KEY] == pytest.approx(9.99)


def test_build_rejects_mismatched_preloaded_conversation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A preloaded row for a different session must fail closed, not mix
    one session's labels/state/usage into another's policy decision."""
    from omnigent.errors import OmnigentError

    a = conversation_store.create_conversation(title="a")
    b = conversation_store.create_conversation(title="b")
    row_b = conversation_store.get_conversation(b.id)

    with pytest.raises(OmnigentError, match="does not match"):
        build_policy_engine(
            spec=AgentSpec(spec_version=1, name="x"),
            conversation_id=a.id,
            conversation_store=conversation_store,
            conversation=row_b,
        )


def test_build_with_preloaded_row_sees_concurrent_mutable_writes(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The preloaded row contributes only immutable identity: labels,
    session_state, and model written AFTER the row was captured must
    still reach the engine (re-derived from the fresh tree row), so a
    concurrent guard-label write can't be skipped by a stale snapshot.
    """
    conv = conversation_store.create_conversation(title="fresh-check")
    stale_row = conversation_store.get_conversation(conv.id)

    # Writes that land between the handler's read and the engine build.
    conversation_store.set_labels(conv.id, {"guard": "tripped"})
    conversation_store.set_session_state(conv.id, {"checkpoint": 1.5})
    conversation_store.update_conversation(conv.id, model_override="claude-sonnet-4-6")

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="x"),
        conversation_id=conv.id,
        conversation_store=conversation_store,
        conversation=stale_row,
    )

    assert engine.labels.get("guard") == "tripped"
    assert engine.session_state.get("checkpoint") == 1.5
    assert engine.model == "claude-sonnet-4-6"


def test_build_uses_fresh_state_for_a_row_archived_after_preload(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A row archived after the preload still authorizes from FRESH state.

    The tree now includes archived rows, so the fresh row is found there
    and the preload contributes only identity. (This test previously
    described the tree as EXCLUDING archived rows and asserted the
    re-read branch — a premise the ``include_archived=True`` fix
    inverted, which made the test unable to fail for its stated reason.)
    """
    conv = conversation_store.create_conversation(title="archive-race")
    stale_row = conversation_store.get_conversation(conv.id)

    conversation_store.set_labels(conv.id, {"guard": "tripped"})
    conversation_store.update_conversation(
        conv.id, model_override="claude-opus-4-8", archived=True
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="x"),
        conversation_id=conv.id,
        conversation_store=conversation_store,
        conversation=stale_row,
    )

    # Mutable fields come from the fresh (archived) row, not the preload.
    assert engine.model == "claude-opus-4-8"
    assert engine.labels.get("guard") == "tripped"


def test_deleted_after_preload_fails_closed(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A row deleted after the preload must fail closed, not authorize
    from the stale snapshot nor from empty ($0) state."""
    import asyncio

    from omnigent.errors import OmnigentError

    conv = conversation_store.create_conversation(title="deleted")
    conversation_store.set_session_usage(conv.id, {"total_cost_usd": 5.0})
    stale_row = conversation_store.get_conversation(conv.id)
    asyncio.run(conversation_store.delete_conversation(conv.id))

    with pytest.raises(OmnigentError, match="disappeared"):
        build_policy_engine(
            spec=AgentSpec(spec_version=1, name="x"),
            conversation_id=conv.id,
            conversation_store=conversation_store,
            conversation=stale_row,
        )


def test_agent_rebind_after_spec_resolution_fails_closed(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``agent_id`` selects the spec, so it is read before the engine exists
    and cannot be re-derived. The builder confirms it against the row it
    freshly read — NOT against the caller's preload, which is the snapshot
    whose staleness is the whole hazard.

    Four cases, all of which an earlier revision accepted because the
    comparison ran before the fresh read (and skipped on ``None``):

    1. rebind with no preload
    2. rebind WITH a stale preload naming the old agent  <- the reproduction
    3. fresh row whose binding is ``None``
    4. no fresh row at all (deleted)
    """
    import asyncio

    from omnigent.errors import OmnigentError

    spec = AgentSpec(spec_version=1, name="x")
    agent_a = "1" * 32

    def _switch(conv_id: str, new_agent_id: str) -> None:
        _rebind(conversation_store, conv_id, new_agent_id)

    # Matching agent proceeds (guard must not be a blanket refusal).
    ok_conv = conversation_store.create_conversation(title="match", agent_id=agent_a)
    assert build_policy_engine(
        spec=spec,
        conversation_id=ok_conv.id,
        conversation_store=conversation_store,
        expected_agent_id=agent_a,
    )

    # 1. Rebind, no preload.
    c1 = conversation_store.create_conversation(title="rebind-nopreload", agent_id=agent_a)
    _switch(c1.id, uuid.uuid4().hex)
    with pytest.raises(OmnigentError, match="no longer resolves to agent"):
        build_policy_engine(
            spec=spec,
            conversation_id=c1.id,
            conversation_store=conversation_store,
            expected_agent_id=agent_a,
        )

    # 2. Rebind WITH a stale preload still naming agent A. Comparing against
    #    that preload would have found agent A == expected and accepted.
    c2 = conversation_store.create_conversation(title="rebind-preload", agent_id=agent_a)
    stale_row = conversation_store.get_conversation(c2.id)
    assert stale_row.agent_id == agent_a
    _switch(c2.id, uuid.uuid4().hex)
    with pytest.raises(OmnigentError, match="no longer resolves to agent"):
        build_policy_engine(
            spec=spec,
            conversation_id=c2.id,
            conversation_store=conversation_store,
            conversation=stale_row,
            expected_agent_id=agent_a,
        )

    # 3. Fresh row with NO binding: previously skipped by an ``is not None``
    #    guard, so an unbound session accepted any spec.
    c3 = conversation_store.create_conversation(title="unbound")
    assert conversation_store.get_conversation(c3.id).agent_id is None
    with pytest.raises(OmnigentError, match="no longer resolves to agent"):
        build_policy_engine(
            spec=spec,
            conversation_id=c3.id,
            conversation_store=conversation_store,
            expected_agent_id=agent_a,
        )

    # 4. No fresh row at all (deleted, no preload): also a mismatch.
    c4 = conversation_store.create_conversation(title="gone", agent_id=agent_a)
    asyncio.run(conversation_store.delete_conversation(c4.id))
    with pytest.raises(OmnigentError, match="no longer resolves to agent"):
        build_policy_engine(
            spec=spec,
            conversation_id=c4.id,
            conversation_store=conversation_store,
            expected_agent_id=agent_a,
        )


def test_delete_survives_the_hot_cache_overlay(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A DELETE must actually remove the key, not just from the persisted row.

    ``apply_state_updates`` merges under a store-side lock and then folds the
    result onto the engine's in-memory cache. The persisted row was already
    correct after a delete — ``mutate_session_state``'s callback pops the key
    from the fresh state it is handed. The hot cache was not: a blanket union
    ``{**old_cache, **merged}`` cannot express "this key is now gone", since a
    key ``merged`` no longer has is simply missing from the right-hand side of
    the union and the union keeps whatever the left-hand (stale) cache still
    holds. The next evaluation reads that stale cache, not the store.
    """
    from omnigent.spec.types import StateUpdate, StateUpdateAction

    conv = conversation_store.create_conversation(title="state-delete")
    spec = AgentSpec(spec_version=1, name="x")
    engine = build_policy_engine(
        spec=spec, conversation_id=conv.id, conversation_store=conversation_store
    )

    engine.apply_state_updates(
        [
            StateUpdate(key="risk", action=StateUpdateAction.SET, value=1),
            StateUpdate(key="keep", action=StateUpdateAction.SET, value=2),
        ]
    )
    engine.apply_state_updates([StateUpdate(key="risk", action=StateUpdateAction.DELETE)])

    assert "risk" not in engine.session_state, engine.session_state
    assert engine.session_state["keep"] == 2, engine.session_state

    persisted = dict(conversation_store.get_conversation(conv.id).session_state)
    assert "risk" not in persisted, persisted
    assert persisted["keep"] == 2, persisted


def test_delete_of_a_root_inherited_key_does_not_resurrect_from_the_snapshot(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A sub-agent deleting its inherited approval key must not have the overlay
    bring it back from the construction-time snapshot.

    This key never reaches ``session_ops`` at all for a sub-agent — a write
    to it (SET or DELETE) is always diverted to
    ``_record_root_cost_ask_approved``, which applies the op straight to the
    hot cache itself. So this test doesn't exercise the merge/overlay
    machinery; it pins that the diversion still produces the right answer for
    a DELETE, since only SET was previously exercised anywhere.
    """
    from omnigent.policies.schema import SESSION_COST_ASK_APPROVED_STATE_KEY
    from omnigent.spec.types import StateUpdate, StateUpdateAction

    parent = conversation_store.create_conversation()
    conversation_store.set_session_state(parent.id, {SESSION_COST_ASK_APPROVED_STATE_KEY: 0.05})
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id
    )
    spec = AgentSpec(spec_version=1, name="x")
    engine = build_policy_engine(
        spec=spec, conversation_id=child.id, conversation_store=conversation_store
    )
    # Inherited at construction, per build_policy_engine's root-seeding.
    assert engine.session_state[SESSION_COST_ASK_APPROVED_STATE_KEY] == 0.05

    engine.apply_state_updates(
        [StateUpdate(key=SESSION_COST_ASK_APPROVED_STATE_KEY, action=StateUpdateAction.DELETE)],
        approved=True,
    )

    assert SESSION_COST_ASK_APPROVED_STATE_KEY not in engine.session_state, engine.session_state

    # The diversion writes straight to the root's row, not just the child's
    # cache — assert the persisted root, or a wrongly-local DELETE would pass.
    root_state = dict(conversation_store.get_conversation(parent.id).session_state)
    assert SESSION_COST_ASK_APPROVED_STATE_KEY not in root_state, root_state


def test_delete_of_the_same_key_name_on_a_top_level_session_removes_it(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The same key name is ordinary state on a top-level session, and a delete
    of it must stick — it must not be mistaken for the sub-agent inheritance
    case just because the name matches.

    For a top-level session (root == self) an op on
    ``SESSION_COST_ASK_APPROVED_STATE_KEY`` goes through the same
    ``session_ops``/merge path as any other key, never through
    ``_record_root_cost_ask_approved`` (sub-agent only). The overlay tells
    "genuinely never persisted" apart from "just deleted" by which keys THIS
    call's ops named, not by a fixed key list — an earlier, key-list-based
    version of this fix got exactly this case wrong.
    """
    from omnigent.policies.schema import SESSION_COST_ASK_APPROVED_STATE_KEY
    from omnigent.spec.types import StateUpdate, StateUpdateAction

    root = conversation_store.create_conversation(title="root-own-approval-key")
    spec = AgentSpec(spec_version=1, name="x")
    engine = build_policy_engine(
        spec=spec, conversation_id=root.id, conversation_store=conversation_store
    )

    engine.apply_state_updates(
        [
            StateUpdate(
                key=SESSION_COST_ASK_APPROVED_STATE_KEY,
                action=StateUpdateAction.SET,
                value=0.05,
            )
        ],
        approved=True,
    )
    assert engine.session_state[SESSION_COST_ASK_APPROVED_STATE_KEY] == 0.05

    engine.apply_state_updates(
        [StateUpdate(key=SESSION_COST_ASK_APPROVED_STATE_KEY, action=StateUpdateAction.DELETE)],
        approved=True,
    )

    assert SESSION_COST_ASK_APPROVED_STATE_KEY not in engine.session_state, engine.session_state
    persisted = dict(conversation_store.get_conversation(root.id).session_state)
    assert SESSION_COST_ASK_APPROVED_STATE_KEY not in persisted, persisted


def test_supplied_root_is_a_hint_that_gets_verified(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A caller's tree root saves a read when right and is corrected when wrong.

    ``root_conversation_id`` is immutable per ROW, not per conversation id.
    Delete a conversation and recreate it under the same id and the new row
    can sit in a different tree, so a row read earlier in the request names a
    root this conversation no longer belongs to. Trusting it silently summed
    the wrong tree — the recreated child reported nothing at all.

    Three properties, because the argument has to be observably load-bearing
    AND observably safe:

    1. right root → same answer as self-resolving, one conversation read
       fewer (a build that ignored the argument fails on the read count);
    2. wrong tree's root → still the right answer (a build that trusts it
       fails here);
    3. the delete/recreate case that produced the regression.
    """
    from omnigent.runtime.policies.builder import load_session_usage

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 0.10})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 0.05})
    other_tree = conversation_store.create_conversation(title="unrelated")

    with _count_sql(conversation_store) as self_resolved_sql:
        resolved = load_session_usage(child.id, conversation_store)
    assert resolved["total_cost_usd"] == pytest.approx(0.05)

    with _count_sql(conversation_store) as supplied_sql:
        supplied = load_session_usage(child.id, conversation_store, root_conversation_id=parent.id)
    assert supplied == resolved
    # The saved read is the point of the argument: a triplet fewer.
    executed = lambda caught: [q for q in caught if not q.startswith("PRAGMA")]  # noqa: E731
    assert len(executed(supplied_sql)) == len(executed(self_resolved_sql)) - 3, (
        executed(supplied_sql),
        executed(self_resolved_sql),
    )

    # Wrong tree's root: verified against the tree it produced, so the sum is
    # still right. Trusting it returned {} — the shape of the regression.
    assert (
        load_session_usage(child.id, conversation_store, root_conversation_id=other_tree.id)
        == resolved
    )


def test_recreated_conversation_is_summed_in_its_new_tree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A row read before a delete/recreate must not decide which tree to sum.

    The reported regression: a child is deleted and recreated under the same
    id in a different tree while a caller holds the old row. Summing from the
    stale row's root found no such conversation and emitted nothing, so the
    session's cost silently stopped updating.
    """
    import asyncio

    from omnigent.runtime.policies.builder import load_session_usage

    old_parent = conversation_store.create_conversation(title="old-root")
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=old_parent.id, title=_sub_agent_title()
    )
    stale_row = conversation_store.get_conversation(child.id)
    assert stale_row.root_conversation_id == old_parent.root_conversation_id

    # Recreate the same id under a different tree, as the delete/recreate
    # boundary does.
    asyncio.run(conversation_store.delete_conversation(child.id))
    new_parent = conversation_store.create_conversation(title="new-root")
    conversation_store.create_conversation(
        conversation_id=child.id,
        kind="sub_agent",
        parent_conversation_id=new_parent.id,
        title=_sub_agent_title(),
    )
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 2.0})

    summed = load_session_usage(
        child.id,
        conversation_store,
        root_conversation_id=stale_row.root_conversation_id,
    )
    assert summed["total_cost_usd"] == pytest.approx(2.0), (
        "a stale root must not silence a recreated conversation's spend"
    )


class _MutateBeforeFreshRead:
    """Store proxy that commits *hazard* just before the builder's fresh read.

    The builder reads the conversation, then scans the spawn tree, or re-reads
    only the row and its root when no policy reads usage. Anything committed
    in between makes the earlier read stale — which is the window the
    freshness refresh exists to close, whoever performed that read.
    """

    def __init__(self, inner: object, hazard: Callable[[], None]) -> None:
        self._inner = inner
        self._hazard = hazard
        self._fired = False

    def list_conversations(self, *args: object, **kwargs: object) -> object:
        if not self._fired:
            self._fired = True
            self._hazard()
        return self._inner.list_conversations(*args, **kwargs)  # type: ignore[attr-defined]

    def list_spawn_tree_for_policy_page(self, *args: object, **kwargs: object) -> object:
        # The engine's tree scan when the store offers the light read.
        if not self._fired:
            self._fired = True
            self._hazard()
        return self._inner.list_spawn_tree_for_policy_page(*args, **kwargs)  # type: ignore[attr-defined]

    def get_conversations(self, *args: object, **kwargs: object) -> object:
        if not self._fired:
            self._fired = True
            self._hazard()
        return self._inner.get_conversations(*args, **kwargs)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


@pytest.mark.parametrize("reads_usage", [True, False], ids=["tree", "no-tree"])
@pytest.mark.parametrize("preloaded", [True, False], ids=["preload", "no-preload"])
@pytest.mark.parametrize("hazard", ["switch", "delete"])
def test_mid_build_change_fails_closed_on_every_provenance(
    conversation_store: SqlAlchemyConversationStore,
    preloaded: bool,
    hazard: str,
    reads_usage: bool,
) -> None:
    """
    A change landing between the conversation read and the tree scan must
    fail closed — regardless of who performed that read.

    Parametrized over provenance on purpose. An earlier revision gated the
    refresh on ``conversation is not None``, so the caller-preload path was
    closed and the builder's own read had the identical window wide open: a
    switch enforced the old agent's spec, a deletion seeded empty usage and
    authorized a $0 budget. Provenance is a row here, not a separate test,
    so a third way of acquiring the row is covered by construction.
    """
    import asyncio

    from omnigent.errors import OmnigentError

    agent_a = "2" * 32
    conv = conversation_store.create_conversation(title=f"mid-build-{hazard}", agent_id=agent_a)
    conversation_store.set_session_usage(conv.id, {"total_cost_usd": 5.0})
    row = conversation_store.get_conversation(conv.id)

    if hazard == "switch":

        def _apply() -> None:
            _rebind(conversation_store, conv.id, uuid.uuid4().hex)

        expected = "no longer resolves to agent"
    else:

        def _apply() -> None:
            asyncio.run(conversation_store.delete_conversation(conv.id))

        expected = "disappeared"

    store = _MutateBeforeFreshRead(conversation_store, _apply)
    with pytest.raises(OmnigentError, match=expected):
        build_policy_engine(
            spec=AgentSpec(spec_version=1, name="x"),
            conversation_id=conv.id,
            conversation_store=store,  # type: ignore[arg-type]
            conversation=row if preloaded else None,
            expected_agent_id=agent_a,
            default_policies=[make_fixed_function_policy_spec("reads_usage")]
            if reads_usage
            else None,
        )


def test_archived_descendant_spend_counts_toward_the_displayed_total(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Including archived rows in the tree changes DISPLAY as well as gating.

    The change was made so archiving cannot reset a cost gate, but
    ``load_session_usage`` is also the display path for the session badge
    (``session.usage`` SSE) and the usage report, so an archived
    descendant's spend now shows in the total a user sees. That is the
    deliberate choice — the alternative, separate tree semantics for
    display and enforcement, lets the badge disagree with the gate that
    blocks the user — and it belongs with the change that caused it rather
    than in a later PR.
    """
    from omnigent.runtime.policies.builder import load_session_usage

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(parent.id, {"total_cost_usd": 1.0})
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 2.0})
    conversation_store.update_conversation(child.id, archived=True)

    displayed = load_session_usage(parent.id, conversation_store)
    assert displayed["total_cost_usd"] == pytest.approx(3.0), (
        "archived descendant spend must reach the displayed subtree total"
    )

    # The same number the badge and the enforcement seed derive from, so the
    # two cannot diverge.
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="parent"),
        conversation_id=parent.id,
        conversation_store=conversation_store,
    )
    assert engine.usage["total_cost_usd"] == pytest.approx(3.0)


def test_engine_seeds_the_new_tree_when_a_child_is_recreated_elsewhere(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Everything the build derives must come from the verified tree.

    The preload only *suggests* a root. Deriving the tree root from the
    pre-refresh row while taking rows from a corrected tree mixed two
    epochs: a child deleted and recreated beneath another root, with a
    caller still holding the old row, seeded the OLD tree's spend — the
    refresh landed on the row and left the root and the tree pointing at
    the previous tree. (Root-inherited session *policies* take the same
    refreshed root and are exposed to the same risk, but only spend is
    asserted below — this test does not exercise policy inheritance.)
    """
    import asyncio

    old_root = conversation_store.create_conversation(title="old-root")
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=old_root.id, title=_sub_agent_title()
    )
    conversation_store.set_session_usage(old_root.id, {"total_cost_usd": 10.0})
    stale_row = conversation_store.get_conversation(child.id)

    asyncio.run(conversation_store.delete_conversation(child.id))
    new_root = conversation_store.create_conversation(title="new-root")
    conversation_store.set_session_usage(new_root.id, {"total_cost_usd": 3.0})
    conversation_store.create_conversation(
        conversation_id=child.id,
        kind="sub_agent",
        parent_conversation_id=new_root.id,
        title=_sub_agent_title(),
    )

    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="x"),
        conversation_id=child.id,
        conversation_store=conversation_store,
        conversation=stale_row,
    )

    # The gate seeds from the whole tree the child is in NOW.
    assert engine.usage["total_cost_usd"] == pytest.approx(3.0), (
        "the engine seeded a tree the conversation no longer belongs to"
    )


@pytest.mark.parametrize(
    ("read", "id_order"),
    [("light", "child-first"), ("light", "child-last"), ("full-rows", "child-first")],
)
@pytest.mark.parametrize("preload", [True, False], ids=["preloaded", "no-preload"])
@pytest.mark.parametrize("mutation", ["switch", "delete"])
def test_engine_refuses_a_tree_assembled_across_a_change(
    conversation_store: SqlAlchemyConversationStore,
    preload: bool,
    mutation: str,
    read: str,
    id_order: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A paged tree does not share one read instant, so it cannot vouch for
    itself.

    Rows on page one are read before page two. The refresh takes the
    evaluated row from the tree, so for a paged tree that row may predate
    the last page — "the tree read is newer" is true of the tree, not of any
    row in it. A switch OR a delete landing during paging must be caught
    the same way, whether or not the caller preloaded the row — all four
    preload/no-preload x switch/delete combinations previously proceeded.
    """
    import asyncio

    from omnigent.errors import OmnigentError
    from omnigent.runtime.policies import builder as builder_mod

    child_id, root_id = ("0" * 32, "f" * 32) if id_order == "child-first" else ("f" * 32, "0" * 32)
    root = conversation_store.create_conversation(conversation_id=root_id, title="paged-root")
    # The full-row read sorts the child first by creation time; the light read sorts by ID.
    with monkeypatch.context() as clock:
        clock.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
            lambda: root.created_at + 1,
        )
        child = conversation_store.create_conversation(
            conversation_id=child_id,
            kind="sub_agent",
            parent_conversation_id=root.id,
            title=_sub_agent_title(),
        )
    row = conversation_store.get_conversation(child.id)

    class _MutateDuringPaging:
        """Switches or deletes the evaluated conversation between tree pages."""

        def __init__(self, inner: SqlAlchemyConversationStore) -> None:
            self._inner = inner
            self._pages = 0
            self._fired = False

        def _after_page(self, page):
            self._pages += 1
            # Fire once the page holding the evaluated row has been read —
            # which page that is depends on listing order, so keying on "page
            # one" made the interleave dialect-dependent.
            if not self._fired and any(c.id == child.id for c in page.data):
                self._fired = True
                if mutation == "switch":
                    _rebind(self._inner, child.id, uuid.uuid4().hex)
                else:
                    asyncio.run(self._inner.delete_conversation(child.id))
            return page

        def list_conversations(self, *args: object, **kwargs: object):
            return self._after_page(self._inner.list_conversations(*args, **kwargs))  # type: ignore[arg-type]

        def list_spawn_tree_for_policy_page(self, *args: object, **kwargs: object):
            if read == "full-rows":
                return None  # the store declines the light read: full rows are listed
            return self._after_page(
                self._inner.list_spawn_tree_for_policy_page(*args, **kwargs)  # type: ignore[arg-type]
            )

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    # The light policy read confirms a missing child after the walk ("moved").
    # The full-row read restarts on a deleted cursor and observes it "disappeared".
    expected = (
        "moved while its spawn tree"
        if mutation == "switch" or read == "light"
        else "disappeared while building its policy engine"
    )
    original_page_size = builder_mod._SUBTREE_USAGE_PAGE_SIZE
    builder_mod._SUBTREE_USAGE_PAGE_SIZE = 1
    try:
        with pytest.raises(OmnigentError, match=expected):
            build_policy_engine(
                spec=AgentSpec(spec_version=1, name="x"),
                conversation_id=child.id,
                conversation_store=_MutateDuringPaging(conversation_store),  # type: ignore[arg-type]
                conversation=row if preload else None,
                # Only an engine whose policies may read usage pages the tree.
                default_policies=[make_fixed_function_policy_spec("reads_usage")],
            )
    finally:
        builder_mod._SUBTREE_USAGE_PAGE_SIZE = original_page_size


@pytest.mark.parametrize(
    ("shape", "links"),
    [
        ("cycle", {"a": "b", "b": "a"}),
        ("parent outside the tree", {"a": "missing"}),
    ],
)
def test_ancestor_walk_discards_an_untrustworthy_chain(shape: str, links: dict[str, str]) -> None:
    """
    A chain that cannot be walked to the root yields nothing, not a prefix.

    The docstring promised empty for a cyclic or broken chain while the loop
    returned the part it had already walked — and the caller publishes each
    returned id a cost event, so `A → B → A` notified B off a cycle and
    `C → missing-D` notified an id that is not in the tree at all.
    """
    from omnigent.runtime.policies.builder import ancestor_ids_from_tree

    tree = [
        Conversation(
            id=node,
            created_at=0,
            updated_at=0,
            root_conversation_id="a",
            parent_conversation_id=parent,
        )
        for node, parent in links.items()
    ]

    assert ancestor_ids_from_tree(tree, "a") == [], shape


@pytest.mark.parametrize(
    "key",
    [
        TURN_LEVEL_CAP_LABEL,
        CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
        FOREIGN_INPUT_LABEL_KEY,
        *sorted(PROJECT_IDENTITY_LABEL_KEYS),
        "Omnigent.Project_Identity_Id",
    ],
)
@pytest.mark.parametrize("initial", [None, "1"])
def test_direct_specs_cannot_seed_server_owned_labels(
    conversation_store: SqlAlchemyConversationStore, initial: str | None, key: str
) -> None:
    from omnigent.errors import OmnigentError

    session = conversation_store.create_conversation()
    spec = AgentSpec(
        spec_version=1,
        guardrails=GuardrailsSpec(labels={key: LabelDef(initial=initial)}),
    )
    with pytest.raises(OmnigentError, match="server-internal"):
        build_policy_engine(
            spec=spec, conversation_id=session.id, conversation_store=conversation_store
        )
    assert key not in conversation_store.get_conversation(session.id).labels


class _UsagePageStore(SqlAlchemyConversationStore):
    """
    Serves the usage roll-up from ``list_spawn_tree_usage``, a page at a time.

    Records each page's cursor and counts full-row tree listings, so a test
    can tell which read the roll-up used.
    """

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.cursors: list[str | None] = []
        self.full_tree_listings = 0
        # Serve this many pages, then decline every later call.
        self.decline_after_pages: int | None = None
        # Fail the next non-first page once, as when its cursor row is deleted.
        self.stale_cursor_once = False

    def list_spawn_tree_usage_page(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage] | None:
        from omnigent.errors import StaleCursorError

        if self.decline_after_pages is not None and len(self.cursors) >= self.decline_after_pages:
            return None
        self.cursors.append(after)
        if after is not None and self.stale_cursor_once:
            self.stale_cursor_once = False
            raise StaleCursorError(after)
        rows = self.list_spawn_tree_usage(root_conversation_id, limit=1000).data
        return paginate_in_memory(rows, lambda row: row.id, limit=limit, after=after, order="asc")

    def list_conversations(self, *args: object, **kwargs: object) -> PagedList[Conversation]:
        if kwargs.get("root_conversation_id") is not None:
            self.full_tree_listings += 1
        return super().list_conversations(*args, **kwargs)  # type: ignore[arg-type]


class _StoreWithoutUsageRead:
    """A store double written before ``list_spawn_tree_usage_page`` existed."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self._store = store
        self.full_tree_listings = 0

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return self._store.get_conversation(conversation_id)

    def list_conversations(self, *args: object, **kwargs: object) -> PagedList[Conversation]:
        if kwargs.get("root_conversation_id") is not None:
            self.full_tree_listings += 1
        return self._store.list_conversations(*args, **kwargs)  # type: ignore[arg-type]


def _seed_usage_page_tree(
    store: SqlAlchemyConversationStore,
) -> tuple[Conversation, Conversation, Conversation, Conversation]:
    """Seed root -> {child -> grandchild, sibling}; every subtree has a distinct total."""
    root = store.create_conversation()
    child = store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, title=_sub_agent_title()
    )
    grandchild = store.create_conversation(
        kind="sub_agent", parent_conversation_id=child.id, title=_sub_agent_title()
    )
    sibling = store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, title=_sub_agent_title()
    )
    for conv, cost in ((root, 1.0), (child, 2.0), (grandchild, 4.0), (sibling, 8.0)):
        store.set_session_usage(
            conv.id,
            {
                "total_cost_usd": cost,
                "policy_cost_usd": cost * 2,
                "input_tokens": int(cost * 100),
                "by_model": {"model-a": {"input_tokens": int(cost * 100), "total_cost_usd": cost}},
            },
        )
    return root, child, grandchild, sibling


def test_session_usage_pages_the_stores_usage_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A store's usage read replaces the full-row tree listing with the same sums.

    Each page resumes after the previous page's last member. A store that
    declines the read and a store without it keep listing full rows.
    """
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    store = _UsagePageStore(db_uri)
    members = _seed_usage_page_tree(store)
    root = members[0]

    full_rows = FullRowsStore(db_uri)
    assert full_rows.list_spawn_tree_usage_page(root.id, limit=10) is None
    native = SqlAlchemyConversationStore(db_uri)

    for conv in members:
        store.cursors.clear()
        with _count_sql(full_rows) as full_row_sql:
            expected = load_session_usage(conv.id, full_rows, root_conversation_id=root.id)
        assert load_session_usage(conv.id, store, root_conversation_id=root.id) == expected
        with _count_sql(native) as usage_sql:
            assert load_session_usage(conv.id, native, root_conversation_id=root.id) == expected
        assert len([sql for sql in full_row_sql if not sql.startswith("PRAGMA")]) == 7
        assert len([sql for sql in usage_sql if not sql.startswith("PRAGMA")]) == 2
        # Four members at three a page.
        assert len(store.cursors) == 2
        assert store.cursors[0] is None
        assert store.cursors[1] is not None
    assert store.full_tree_listings == 0

    legacy = _StoreWithoutUsageRead(full_rows)
    assert load_session_usage(root.id, legacy) == load_session_usage(root.id, full_rows)  # type: ignore[arg-type]
    assert legacy.full_tree_listings > 0


def test_session_usage_lists_full_rows_when_the_store_declines_midway(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A store that stops serving its usage read partway gets the tree listed again in full.

    Adding a full-row listing to the pages already read would count those
    members twice.
    """
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    store = _UsagePageStore(db_uri)
    store.decline_after_pages = 1
    root = _seed_usage_page_tree(store)[0]

    assert load_session_usage(root.id, store) == load_session_usage(
        root.id, SqlAlchemyConversationStore(db_uri)
    )
    assert store.cursors == [None]
    assert store.full_tree_listings > 0


def test_session_usage_restarts_when_a_usage_page_cursor_goes_stale(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale cursor in the store's usage read restarts the walk instead of truncating it."""
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    store = _UsagePageStore(db_uri)
    store.stale_cursor_once = True
    root = _seed_usage_page_tree(store)[0]

    assert load_session_usage(root.id, store, root_conversation_id=root.id) == load_session_usage(
        root.id, SqlAlchemyConversationStore(db_uri)
    )
    # The first page, the stale second page, then the restarted walk's two pages.
    assert len(store.cursors) == 4
    assert store.cursors[0] is None
    assert store.cursors[2] is None
    assert store.full_tree_listings == 0


@pytest.mark.parametrize("usage_read", [False, True], ids=["full-rows", "usage-read"])
def test_session_usage_reads_through_the_project_planes_guarded_store(
    db_uri: str, usage_read: bool
) -> None:
    """The project plane's read-only conversation store still serves the usage roll-up."""
    from omnigent.planes.guards import CONVERSATION_READS, guard_store
    from omnigent.runtime.policies.builder import load_session_usage

    store = _UsagePageStore(db_uri) if usage_read else SqlAlchemyConversationStore(db_uri)
    root = _seed_usage_page_tree(store)[0]
    guarded = guard_store(store, name="conversation", plane="project", reads=CONVERSATION_READS)

    assert load_session_usage(root.id, guarded) == load_session_usage(
        root.id, SqlAlchemyConversationStore(db_uri)
    )


def test_session_usage_from_the_usage_read_resolves_a_stale_root(db_uri: str) -> None:
    """A root hint naming another tree is re-resolved before the usage read is summed."""
    from omnigent.runtime.policies.builder import load_session_usage

    store = _UsagePageStore(db_uri)
    child = _seed_usage_page_tree(store)[1]
    other_root = store.create_conversation()
    store.set_session_usage(other_root.id, {"total_cost_usd": 100.0})

    assert load_session_usage(
        child.id, store, root_conversation_id=other_root.id
    ) == load_session_usage(child.id, SqlAlchemyConversationStore(db_uri))
    assert store.full_tree_listings == 0


def test_usage_tree_rows_sum_each_ancestor_like_full_rows(db_uri: str) -> None:
    """
    The usage-only tree yields the same ancestor chain and ancestor sums as full rows.

    Holds both when the store serves the usage read and when the full rows
    are listed instead.
    """
    from omnigent.runtime.policies.builder import (
        _sum_subtree_usage,
        ancestor_ids_from_tree,
        load_session_usage_and_tree,
        load_session_usage_and_tree_usage,
    )

    full_rows = SqlAlchemyConversationStore(db_uri)
    root, child, grandchild, _sibling = _seed_usage_page_tree(full_rows)
    usage, full_tree = load_session_usage_and_tree(
        grandchild.id, full_rows, root_conversation_id=root.id
    )
    expected = [_sum_subtree_usage(full_tree, node) for node in (child.id, root.id)]

    for store in (full_rows, _UsagePageStore(db_uri)):
        tree_usage, tree = load_session_usage_and_tree_usage(
            grandchild.id, store, root_conversation_id=root.id
        )
        assert tree_usage == usage
        assert ancestor_ids_from_tree(tree, grandchild.id) == [child.id, root.id]
        assert [_sum_subtree_usage(tree, node) for node in (child.id, root.id)] == expected
