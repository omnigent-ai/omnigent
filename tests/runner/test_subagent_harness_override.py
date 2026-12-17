"""Tests for the allowlisted ``args.harness`` sub-agent override helpers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.runner.tool_dispatch import (
    _subagent_allowed_harnesses,
    _subagent_harness_override_from_args,
)


def test_harness_override_absent_returns_none() -> None:
    assert _subagent_harness_override_from_args({"args": {"input": "hi"}}) is None
    assert _subagent_harness_override_from_args({"args": "plain string"}) is None


def test_harness_override_extracted() -> None:
    args = {"args": {"input": "hi", "harness": "opencode-native"}}
    assert _subagent_harness_override_from_args(args) == "opencode-native"


def test_harness_override_non_string_raises() -> None:
    with pytest.raises(ValueError, match="harness"):
        _subagent_harness_override_from_args({"args": {"input": "hi", "harness": 5}})


def _spec_with(allowed: object) -> SimpleNamespace:
    config = {"harness": "codex-native"}
    if allowed is not None:
        config["allowed_harnesses"] = allowed
    sub = SimpleNamespace(name="codex", executor=SimpleNamespace(config=config))
    return SimpleNamespace(sub_agents=[sub])


def test_allowed_harnesses_reads_and_canonicalizes() -> None:
    spec = _spec_with(["codex-native", "native-opencode"])
    allowed = _subagent_allowed_harnesses("codex", spec)
    # native-opencode canonicalizes to opencode-native.
    assert allowed == frozenset({"codex-native", "opencode-native"})


def test_allowed_harnesses_empty_when_undeclared() -> None:
    assert _subagent_allowed_harnesses("codex", _spec_with(None)) == frozenset()


def test_allowed_harnesses_empty_for_unknown_subagent() -> None:
    assert _subagent_allowed_harnesses("nope", _spec_with(["codex-native"])) == frozenset()


def test_allowed_harnesses_no_spec() -> None:
    assert _subagent_allowed_harnesses("codex", None) == frozenset()


def test_spec_allowed_harnesses_accepts_object_config_and_rejects_scalars() -> None:
    from omnigent.models.model_catalog import spec_allowed_harnesses

    config = SimpleNamespace(
        allowed_harnesses=(" genie ", "openai-agents-sdk", "genie", "acp:goose", 7)
    )
    spec = SimpleNamespace(executor=SimpleNamespace(config=config))
    assert spec_allowed_harnesses(spec) == ("genie", "openai-agents", "acp:goose")
    scalar = SimpleNamespace(executor=SimpleNamespace(config={"allowed_harnesses": "genie"}))
    assert spec_allowed_harnesses(scalar) == ()
    assert spec_allowed_harnesses(SimpleNamespace(executor=None)) == ()


@pytest.mark.parametrize(
    ("selection", "allowed", "expected"),
    [
        ("claude", ["claude-sdk"], True),
        ("pi", ["claude-sdk"], False),
        ("acp:goose", ["acp"], True),
        ("acp:goose", ["acp:goose"], True),
        ("acp:other", ["acp:goose"], False),
        # A bare acp launches the default ACP agent, which may not be the named one.
        ("acp", ["acp:goose"], False),
    ],
)
def test_harness_allowlisted_matches_named_acp_agents(
    selection: str, allowed: list[str], expected: bool
) -> None:
    from omnigent.models.model_catalog import harness_allowlisted

    assert harness_allowlisted(selection, allowed) is expected


def test_spec_inherits_parent_harness_rejects_string_true() -> None:
    from omnigent.models.model_catalog import spec_inherits_parent_harness

    spec = SimpleNamespace(executor=SimpleNamespace(config={"inherit_parent_harness": "true"}))
    assert spec_inherits_parent_harness(spec) is False


_INHERITING_WORKER = {"allowed_harnesses": ["codex", "genie"], "inherit_parent_harness": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared", "worker_config", "parent_harness", "explicit_harness", "expected"),
    [
        ("claude-sdk", _INHERITING_WORKER, "codex", None, "codex"),
        # An alias in the parent snapshot still matches the canonical allowlist.
        (
            "claude-sdk",
            {"allowed_harnesses": ["openai-agents"], "inherit_parent_harness": True},
            "openai-agents-sdk",
            None,
            "openai-agents",
        ),
        # Opted out: the worker keeps its declared harness.
        ("claude-sdk", {"allowed_harnesses": ["codex"]}, "codex", None, None),
        # The parent's harness is outside the worker's allowlist.
        ("claude-sdk", _INHERITING_WORKER, "pi", None, None),
        # The parent already runs the worker's declared (and allowed) harness.
        (
            "claude-sdk",
            {"allowed_harnesses": ["claude-sdk", "codex"], "inherit_parent_harness": True},
            "claude-sdk",
            None,
            None,
        ),
        # A namespaced ACP parent passes on which ACP agent to launch.
        (
            "acp",
            {"allowed_harnesses": ["acp"], "inherit_parent_harness": True},
            "acp:second",
            None,
            "acp:second",
        ),
        # A parent on an ACP agent the worker's list doesn't name.
        (
            "claude-sdk",
            {"allowed_harnesses": ["acp:first"], "inherit_parent_harness": True},
            "acp:second",
            None,
            None,
        ),
        # No parent snapshot: inheritance is best-effort.
        ("claude-sdk", _INHERITING_WORKER, None, None, None),
        # An explicit allowlisted ``args.harness`` wins over inheritance.
        ("claude-sdk", _INHERITING_WORKER, "codex", "genie", "genie"),
        # An explicit ACP pick keeps the agent name the allowlist names.
        ("claude-sdk", {"allowed_harnesses": ["acp:goose"]}, None, "acp:goose", "acp:goose"),
    ],
)
async def test_subagent_inherits_parent_harness_only_when_allowlisted(
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    worker_config: dict[str, object],
    parent_harness: str | None,
    explicit_harness: str | None,
    expected: str | None,
) -> None:
    from tests.runner.test_subagent_model_inheritance import (
        _dispatch_without_model,
        _spec_with_worker,
        _stub_worker_launchable,
    )

    _stub_worker_launchable(monkeypatch)
    conv_id = f"conv_parent_harness_{declared}_{parent_harness}_{explicit_harness}".replace(
        ":", "_"
    )
    snapshot = None
    if parent_harness is not None:
        snapshot = {"id": conv_id, "agent_id": "ag_parent", "harness": parent_harness}
    bodies = await _dispatch_without_model(
        monkeypatch,
        agent_spec=_spec_with_worker(declared, worker_config=worker_config),
        conv_id=conv_id,
        parent_snapshot=snapshot,
        explicit_harness=explicit_harness,
    )
    assert bodies[0].get("harness_override") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_allowed", [["acp"], ["acp:goose"]])
async def test_subagent_inherits_a_parent_declared_named_acp_agent(
    monkeypatch: pytest.MonkeyPatch, worker_allowed: list[str]
) -> None:
    from tests.runner.test_subagent_model_inheritance import (
        _dispatch_without_model,
        _spec_with_worker,
        _stub_worker_launchable,
    )

    _stub_worker_launchable(monkeypatch)
    agent_spec = _spec_with_worker(
        "claude-sdk",
        worker_config={"allowed_harnesses": worker_allowed, "inherit_parent_harness": True},
    )
    agent_spec.executor = SimpleNamespace(type="omnigent", config={"harness": "acp:goose"})
    conv_id = f"conv_parent_declared_acp_{len(worker_allowed[0])}"
    # Without an override, the parent snapshot reports the declared harness canonically.
    bodies = await _dispatch_without_model(
        monkeypatch,
        agent_spec=agent_spec,
        conv_id=conv_id,
        parent_snapshot={"id": conv_id, "agent_id": "ag_parent", "harness": "acp"},
    )
    assert bodies[0].get("harness_override") == "acp:goose"
