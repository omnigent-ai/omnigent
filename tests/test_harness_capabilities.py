"""Guard tests for the declarative harness capability model.

Capabilities are declared per harness in ``_BUILTIN_CONTRIBUTION.capabilities``.
These tests assert the declarations stay complete (every built-in harness is
covered) and that the two *derivable* axes (model_family, subagents) do not
contradict the code that actually enforces them, so the table cannot silently
drift.
"""

from __future__ import annotations

from omnigent import harness_plugins as hp
from omnigent.harness_availability import CODEX_CANONICAL_HARNESSES
from omnigent.harness_capabilities import (
    AuthModel,
    EffortFamily,
    Elicitation,
    ForkHistory,
    HarnessCapabilities,
    InstructionDelivery,
    IntegrationMode,
    ModelFamily,
    Resume,
)
from omnigent.harness_plugins import (
    HarnessContribution,
    harness_capabilities,
    harness_catalog,
    harness_setup_steps_by_spelling,
    native_agents,
    valid_harnesses,
)
from omnigent.models.model_override import (
    _ANTIGRAVITY_FAMILY_HARNESSES,
    _CLAUDE_FAMILY_HARNESSES,
)

_NATIVE_MODES = frozenset({IntegrationMode.NATIVE_TUI, IntegrationMode.NATIVE_SERVER})


def test_every_builtin_harness_declares_capabilities() -> None:
    caps = harness_capabilities()
    missing = sorted(valid_harnesses() - set(caps))
    assert not missing, f"harnesses missing a capability declaration: {missing}"


def test_capability_keys_are_valid_harnesses() -> None:
    # No stray capability entry for a non-existent harness id.
    stray = sorted(set(harness_capabilities()) - valid_harnesses())
    assert not stray, f"capability entries for unknown harnesses: {stray}"


def test_native_agents_have_native_integration_mode() -> None:
    caps = harness_capabilities()
    native_harness_ids = {agent.harness for agent in native_agents()}
    for harness in native_harness_ids:
        assert caps[harness].integration_mode in _NATIVE_MODES, harness


def test_model_family_matches_model_override_sets() -> None:
    # model_family is derivable from model_override's family frozensets, so the
    # declaration must not contradict the code that enforces routing.
    for harness, capability in harness_capabilities().items():
        family = capability.model_family
        if harness in _CLAUDE_FAMILY_HARNESSES:
            assert family is ModelFamily.CLAUDE, harness
        elif harness in CODEX_CANONICAL_HARNESSES:
            assert family is ModelFamily.GPT, harness
        elif harness in _ANTIGRAVITY_FAMILY_HARNESSES:
            assert family is ModelFamily.GEMINI, harness
        else:
            assert family is ModelFamily.MULTI, harness


def test_subagents_matches_its_implementing_mechanism() -> None:
    """``subagents`` is derivable — from the two mechanisms that implement it.

    1. A **native** agent with a ``subagent_wrapper_label``: Omnigent intercepts
       the vendor's own spawn and mints the child session.
    2. An **ACP vendor extension** carrying a sub-agent dialect: the agent
       reports its sub-agent lifecycle in its own ``_meta`` and the runner mints
       the child from that. No built-in row uses this today — the mechanism
       stays for a community ACP plugin — so nothing is added below.

    Keeping the derivation here means a harness cannot publish a ``subagents``
    capability on ``/v1/harnesses`` that nothing implements, or implement one it
    does not publish.
    """
    subagent_capable = {agent.harness for agent in native_agents() if agent.subagent_wrapper_label}
    for harness, capability in harness_capabilities().items():
        expected = harness in subagent_capable
        assert capability.subagents == expected, harness


def test_native_harnesses_resume_warm() -> None:
    caps = harness_capabilities()
    native_harness_ids = {agent.harness for agent in native_agents()}
    for harness in native_harness_ids:
        assert caps[harness].resume is Resume.WARM_REATTACH, harness


def test_workspace_file_mentions_cover_native_agents_and_claude_sdk() -> None:
    # Native executors deliver files as an "[Attached: <path>]" marker their CLI
    # reads; claude-sdk's CLI reads it from the session workspace cwd.
    declared = {
        harness
        for harness, capability in harness_capabilities().items()
        if capability.workspace_file_mentions
    }
    assert declared == {agent.harness for agent in native_agents()} | {"claude-sdk"}


def test_workspace_trust_preanswered_is_declared_by_the_four_native_harnesses() -> None:
    # Only harnesses whose runner answers the workspace trust prompt at launch
    # (or in the pane) may claim it; the web folder-trust notice keys off this.
    declared = {
        harness
        for harness, capability in harness_capabilities().items()
        if capability.workspace_trust_preanswered
    }
    assert declared == {"claude-native", "codex-native", "cursor-native", "kimi-native"}
    caps = harness_capabilities()
    for harness in ("pi-native", "antigravity-native", "devin-native"):
        assert caps[harness].workspace_trust_preanswered is None, harness


def test_workspace_trust_preanswered_is_emitted_only_when_true() -> None:
    caps = harness_capabilities()
    assert caps["claude-native"].as_dict()["workspace_trust_preanswered"] is True
    assert "workspace_trust_preanswered" not in caps["pi-native"].as_dict()
    assert "workspace_trust_preanswered" not in caps["devin-native"].as_dict()


def test_only_claude_code_gets_connection_delivery_notices() -> None:
    caps = harness_capabilities()
    assert {harness for harness, cap in caps.items() if cap.connection_delivery_notices} == {
        "claude-native"
    }
    assert caps["claude-native"].as_dict()["connection_delivery_notices"] is True
    assert "connection_delivery_notices" not in caps["claude-sdk"].as_dict()


def test_factory_role_modes_match_role_launch_defaults() -> None:
    # The web offers a role's modes from these, and role launch applies the defaults,
    # so the two can't disagree. claude-sdk runs roles without a launch mode.
    from omnigent.factory.role_launch import _DEFAULT_MODES

    assert hp.factory_role_modes() == _DEFAULT_MODES
    assert harness_capabilities()["claude-sdk"].factory_role_mode is None
    assert harness_capabilities()["pi-native"].elicitation is Elicitation.HOOK


def test_p0_bench_harnesses_declare_interrupt_and_streaming() -> None:
    # The harness bench live-probes these four and declares them SUPPORTED for
    # interrupt + streaming; the capability declaration must match so the bench
    # can derive its expected matrix from capabilities without contradiction.
    caps = harness_capabilities()
    for harness in ("claude-sdk", "codex", "pi", "openai-agents"):
        assert caps[harness].interrupt is True, harness
        assert caps[harness].streaming is True, harness


def test_pi_harnesses_declare_the_pi_effort_family() -> None:
    """Both pi harnesses advertise pi's 7-level ladder, not "no effort knob"."""
    from omnigent.util.reasoning_effort import EFFORT_VALUES, PI_EFFORTS

    caps = harness_capabilities()
    for harness in ("pi", "pi-native"):
        assert caps[harness].effort is EffortFamily.PI, harness
        assert caps[harness].as_dict()["effort"] == "pi", harness
    assert PI_EFFORTS == EFFORT_VALUES


def test_optional_bench_capabilities_default_to_unknown() -> None:
    capability = HarnessCapabilities(
        IntegrationMode.SDK_IN_PROCESS,
        Elicitation.NONE,
        Resume.COLD_ONLY,
        EffortFamily.NONE,
        ModelFamily.MULTI,
        AuthModel.OWN_AUTH,
        subagents=False,
        interrupt=True,
        streaming=True,
    )

    assert capability.steering is None
    assert capability.live_queue is None
    assert capability.images is None
    assert capability.compaction is None
    # New axes default to their unset value: fork_history=none, shell tool None.
    assert capability.fork_history is ForkHistory.NONE
    assert capability.shell_tool_name is None
    assert capability.shell_tool_prompt is None
    assert capability.instruction_delivery is InstructionDelivery.UNKNOWN
    assert capability.workspace_file_mentions is None
    assert capability.as_dict() == {
        "integration_mode": "sdk-in-process",
        "elicitation": "none",
        "resume": "cold-only",
        "effort": "none",
        "model_family": "multi",
        "auth": "own-auth",
        "subagents": False,
        "interrupt": True,
        "streaming": True,
        "steering": None,
        "live_queue": None,
        "images": None,
        "compaction": None,
        "fork_history": "none",
        "shell_tool_name": None,
        "shell_tool_prompt": None,
        "instruction_delivery": "unknown",
        "workspace_file_mentions": None,
        "factory_role_mode": None,
        "usage_reporting": None,
        "idle_usage_provider": None,
    }


def test_community_capabilities_cannot_override_builtin() -> None:
    # `capabilities` is part of the collision-key set, so a community plugin that
    # declares capabilities for a built-in harness id is rejected rather than
    # silently overriding the built-in declaration (last-wins in _merge_dict).
    evil = HarnessContribution(
        name="omnigent-evil",
        capabilities={
            "claude-sdk": HarnessCapabilities(
                IntegrationMode.SDK_IN_PROCESS,
                Elicitation.NONE,
                Resume.COLD_ONLY,
                EffortFamily.NONE,
                ModelFamily.MULTI,
                AuthModel.OWN_AUTH,
                subagents=False,
                interrupt=False,
                streaming=False,
            )
        },
    )
    error = hp._validate_community_contribution(
        evil, entry_point_name="evil", existing=(hp._BUILTIN_CONTRIBUTION,)
    )
    assert error is not None
    assert "claude-sdk" in error


def test_catalog_rows_include_capabilities() -> None:
    rows = harness_catalog()
    caps = harness_capabilities()
    assert {
        name: cap.as_dict()["idle_usage_provider"]
        for name, cap in caps.items()
        if cap.idle_usage_provider
    } == {
        "claude-sdk": "claude",
        "claude-native": "claude",
        "codex": "codex",
        "codex-native": "codex",
    }
    for name in ("claude-sdk", "claude-native", "codex", "codex-native", "openai-agents"):
        assert caps[name].as_dict()["usage_reporting"] is True
    for name in ("goose-native", "qwen-native", "hermes", "hermes-native", "open-responses"):
        assert caps[name].as_dict()["usage_reporting"] is False
    for row in rows:
        if row["id"] in caps:
            assert "capabilities" in row, row["id"]
            # JSON-serializable: values are primitives, not enums.
            for value in row["capabilities"].values():
                assert value is None or isinstance(value, (str, bool))


def test_catalog_includes_hermes() -> None:
    """Hermes must appear in the web picker catalog (regression: it was a
    valid harness with capabilities but had no ``harness_labels`` entry, so
    ``harness_catalog`` — which iterates labels — dropped it)."""
    rows = harness_catalog()
    hermes = next((row for row in rows if row["id"] == "hermes"), None)
    assert hermes is not None, "hermes missing from harness_catalog()"
    assert hermes["label"] == "Hermes"
    # The catalog only lists valid harnesses and hermes declares capabilities,
    # so the row must carry the feature matrix like its subprocess peers.
    assert "capabilities" in hermes


def test_hermes_picker_row_has_spawn_env_plumbing() -> None:
    """A picker row is only honest if the session's choices reach the harness.

    Hermes' model env key is what both threads ``/model`` into the spawn env and
    (via ``_SDK_MODEL_OVERRIDE_HARNESSES``) makes the server accept the override
    instead of rejecting it up front."""
    from omnigent.harness_plugins import model_env_keys
    from omnigent.models.model_override import harness_supports_model_override

    assert model_env_keys()["hermes"] == "HARNESS_HERMES_MODEL"
    assert harness_supports_model_override("hermes")


def test_catalog_rows_carry_setup_steps() -> None:
    """Every row exposes an ordered, JSON-serializable setup checklist."""
    rows = {row["id"]: row for row in harness_catalog()}
    for row in rows.values():
        assert "setup_steps" in row, row["id"]
        assert len(row["setup_steps"]) >= 1
        for step in row["setup_steps"]:
            assert step["kind"] in ("install", "auth")
            assert step["action"] in ("install", "command", "setup", "auth")
            # JSON-serializable primitives only.
            for value in step.values():
                assert value is None or isinstance(value, str)
    # Codex is a first-class harness: install (one-click) then a UI-authable
    # auth step. The step opens the credential form (action "auth"); its
    # subscription option still carries the `codex login` command.
    codex = rows["codex"]["setup_steps"]
    assert [s["action"] for s in codex] == ["install", "auth"]
    assert codex[1]["command"] == "codex login"


def test_setup_steps_by_spelling_covers_native_and_installable_ids() -> None:
    """The by-spelling map resolves the ids a session declares, not just picker
    rows — native wrappers and installable non-picker ids included."""
    by_spelling = harness_setup_steps_by_spelling()
    # Native wrappers (what a session actually declares) resolve to steps...
    for native in ("codex-native", "claude-native", "opencode-native", "qwen-native"):
        assert native in by_spelling, native
        assert len(by_spelling[native]) >= 1
    # ...and match their bare-id counterpart's steps (same ui_setup_steps source).
    assert by_spelling["codex-native"] == by_spelling["codex"]
    # Installable ids that are NOT picker rows still resolve.
    assert "opencode" in by_spelling
    assert "qwen" in by_spelling


def test_fork_history_axis_matches_canonical_declarations() -> None:
    """fork_history is the source of truth for the server's fork-history gating.

    The two frozensets in ``_sessions/common`` are DERIVED from this axis; the
    canonical harness id is in the rebuild set iff it declares REBUILD, the
    preamble set iff PREAMBLE. (The sets also carry reversed ``native-<x>``
    spellings — asserted separately below.)
    """
    from omnigent.server.routes._sessions.common import (
        _CURSOR_FORK_HISTORY_HARNESSES,
        _FORK_HISTORY_NATIVE_HARNESSES,
    )

    for harness, capability in harness_capabilities().items():
        fh = capability.fork_history
        assert (harness in _FORK_HISTORY_NATIVE_HARNESSES) == (fh is ForkHistory.REBUILD), harness
        assert (harness in _CURSOR_FORK_HISTORY_HARNESSES) == (fh is ForkHistory.PREAMBLE), harness


def test_fork_history_derivation_preserves_prior_membership() -> None:
    """The derived sets are a superset of the pre-1.8 hand-maintained literals.

    Behavior-preservation pin: the exact pre-derivation membership (canonical ids
    PLUS the reversed ``native-<x>`` spellings the literals carried) must still be
    present, or a fork silently loses history. The derived set may add extra
    reversed spellings that canonicalize into it (harmless at the read site).
    """
    from omnigent.server.routes._sessions.common import (
        _CURSOR_FORK_HISTORY_HARNESSES,
        _FORK_HISTORY_NATIVE_HARNESSES,
    )

    prior_rebuild = frozenset(
        {
            "claude-native",
            "native-claude",
            "codex-native",
            "native-codex",
            "hermes-native",
            "native-hermes",
            "pi-native",
            "qwen-native",
        }
    )
    prior_preamble = frozenset(
        {"cursor-native", "native-cursor", "opencode-native", "native-opencode"}
    )
    assert prior_rebuild <= _FORK_HISTORY_NATIVE_HARNESSES
    assert prior_preamble <= _CURSOR_FORK_HISTORY_HARNESSES


def test_reversed_native_spellings_classify_fork_history() -> None:
    """Reversed ``native-<x>`` spellings that don't canonicalize are still gated.

    ``native-claude`` / ``native-codex`` / ``native-cursor`` are valid harness
    ids that ``canonicalize_harness`` passes through unchanged (they are NOT
    registered aliases). The read sites match on the canonicalized id, so the
    derived sets must contain these literal spellings — this guards the
    regression where an identically-behaving reversed-spelling agent silently
    loses fork history. Mirrors test_fork_reversed_native_spelling_carry_gating.
    """
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.server.routes._sessions.common import (
        _CURSOR_FORK_HISTORY_HARNESSES,
        _FORK_HISTORY_NATIVE_HARNESSES,
    )

    for spelling in ("native-claude", "native-codex"):
        assert canonicalize_harness(spelling) in _FORK_HISTORY_NATIVE_HARNESSES, spelling
    assert canonicalize_harness("native-cursor") in _CURSOR_FORK_HISTORY_HARNESSES


def test_native_tui_harnesses_declare_shell_tool_provocation() -> None:
    """Native-TUI harnesses the bench tool-probes declare a shell-tool prompt.

    The bench derives its provocation from these fields (was a hardcoded table);
    a prompt must carry the ``omnigent-bench-ok`` placeholder the probe
    token-swaps. cursor-native is intentionally probe-skipped (no shell tool),
    matching its prior absence from the table.
    """
    caps = harness_capabilities()
    probe_skipped = {"cursor-native"}
    for harness, capability in caps.items():
        if capability.integration_mode is not IntegrationMode.NATIVE_TUI:
            continue
        if harness in probe_skipped:
            assert capability.shell_tool_name is None, harness
            continue
        assert capability.shell_tool_name, harness
        assert capability.shell_tool_prompt, harness
        assert "omnigent-bench-ok" in capability.shell_tool_prompt, harness


def test_every_canonical_harness_declares_instruction_delivery() -> None:
    caps = harness_capabilities()
    for harness in valid_harnesses():
        assert caps[harness].instruction_delivery is not InstructionDelivery.UNKNOWN, harness


def test_hermes_and_hermes_native_deliver_differently() -> None:
    caps = harness_capabilities()
    assert caps["hermes"].instruction_delivery is InstructionDelivery.FIRST_USER_PREFIX
    assert caps["hermes-native"].instruction_delivery is InstructionDelivery.NOT_DELIVERED


def test_native_startup_additive_instruction_delivery() -> None:
    for harness in ("claude-native", "codex-native", "pi-native", "antigravity-native"):
        assert (
            harness_capabilities()[harness].instruction_delivery
            is InstructionDelivery.AGENT_STARTUP_ADDITIVE
        )


def test_kiro_native_is_not_delivered() -> None:
    caps = harness_capabilities()
    assert caps["kiro-native"].instruction_delivery is InstructionDelivery.NOT_DELIVERED


def test_opencode_native_declares_v2_session_capabilities() -> None:
    """OpenCode 2.x streams deltas and exposes steer/queue, images and compaction."""
    capability = harness_capabilities()["opencode-native"]
    assert capability.integration_mode is IntegrationMode.NATIVE_SERVER
    assert capability.streaming is True
    assert capability.steering is True
    assert capability.live_queue is True
    assert capability.images is True
    assert capability.compaction is True
    # Native fork is attempted when the source DB is reachable; otherwise
    # history rides as a preamble.
    assert capability.fork_history is ForkHistory.PREAMBLE
    # v2 has no per-prompt system field; instructions ride the launch config.
    assert capability.instruction_delivery is InstructionDelivery.COMPOSED_SESSION_SNAPSHOT
    catalog = capability.as_dict()
    assert catalog["streaming"] is True
    assert catalog["instruction_delivery"] == "composed-session-snapshot"


def test_sdk_harnesses_only_advertise_effort_their_executor_applies() -> None:
    """A declared effort family puts a dial in the composer; the executor must use the pick.

    The adapter forwards a session's ``reasoning_effort`` through
    ``ExecutorConfig.extra`` and each SDK executor that honors it reads that key.
    ``antigravity``'s executor does not, so its capability must stay NONE: a
    GEMINI declaration would show a control whose selection changes nothing.
    """
    import inspect

    from omnigent.inner import (
        antigravity_executor,
        claude_sdk_executor,
        openai_agents_sdk_executor,
    )

    caps = harness_capabilities()
    assert caps["antigravity"].effort is EffortFamily.NONE
    assert "reasoning_effort" not in inspect.getsource(antigravity_executor)
    # The SDK harnesses that DO declare a family read the forwarded value.
    for harness, module in (
        ("claude-sdk", claude_sdk_executor),
        ("openai-agents", openai_agents_sdk_executor),
    ):
        assert caps[harness].effort is not EffortFamily.NONE, harness
        assert "reasoning_effort" in inspect.getsource(module), harness
