"""Unit tests for small stateful and lookup helpers in ``omnigent.repl._repl``.

Covers the approval state machine, the ``/help`` listing, and the ``/model``
provider-default and catalog-validation helpers.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rich.console import Console

from omnigent.repl._repl import (
    COMMANDS,
    _ApprovalState,
    _ApprovalVerdict,
    _cmd_help,
    _model_validation_warning,
    _resolve_provider_default_model,
    _resolved_elsewhere_label,
)

# ── approval state ───────────────────────────────────────────


async def test_approval_starts_idle_and_ignores_verdicts() -> None:
    state = _ApprovalState()

    assert state.pending is False
    assert state.resolve_verdict(_ApprovalVerdict.APPROVE_ONCE) is False


@pytest.mark.parametrize(
    ("verdict", "approved"),
    [
        (_ApprovalVerdict.APPROVE_ONCE, True),
        (_ApprovalVerdict.APPROVE_ALWAYS, True),
        (_ApprovalVerdict.REFUSE, False),
    ],
)
async def test_resolve_verdict_completes_the_pending_future(
    verdict: _ApprovalVerdict, approved: bool
) -> None:
    state = _ApprovalState()
    future = state.begin("policy_a", "tool_call")
    assert state.pending is True

    assert state.resolve_verdict(verdict) is True

    assert future.result() is approved
    state.finish(None)
    assert state.pending is False
    # Resolving is one-shot: a second verdict finds nothing pending.
    assert state.resolve_verdict(verdict) is False


async def test_approve_always_caches_only_that_policy_and_phase() -> None:
    state = _ApprovalState()
    state.begin("policy_a", "tool_call")
    state.resolve_verdict(_ApprovalVerdict.APPROVE_ALWAYS)

    assert state.is_pre_approved("policy_a", "tool_call") is True
    assert state.is_pre_approved("policy_a", "request") is False
    assert state.is_pre_approved("policy_b", "tool_call") is False


@pytest.mark.parametrize("verdict", [_ApprovalVerdict.APPROVE_ONCE, _ApprovalVerdict.REFUSE])
async def test_other_verdicts_do_not_populate_the_always_cache(verdict: _ApprovalVerdict) -> None:
    state = _ApprovalState()
    state.begin("policy_a", "tool_call")
    state.resolve_verdict(verdict)

    assert state.is_pre_approved("policy_a", "tool_call") is False


async def test_concurrent_approvals_keep_order_and_independent_verdicts() -> None:
    state = _ApprovalState()
    shown: list[str] = []
    first = state.begin(
        "policy_a", "tool_call", elicitation_id="a", on_activate=lambda: shown.append("a")
    )
    second = state.begin(
        "policy_b", "request", elicitation_id="b", on_activate=lambda: shown.append("b")
    )
    assert shown == ["a"]
    assert not first.done() and not second.done()
    assert state.resolve_verdict(_ApprovalVerdict.APPROVE_ALWAYS)
    assert first.result() is True and not second.done()
    state.finish("a")
    assert shown == ["a", "b"]
    assert state.is_pre_approved("policy_a", "tool_call")
    assert state.resolve_verdict(_ApprovalVerdict.REFUSE)
    assert second.result() is False


async def test_queued_external_resolution_does_not_change_active_prompt() -> None:
    from omnigent.repl._repl import _EXTERNALLY_RESOLVED

    state = _ApprovalState()
    shown: list[str] = []
    first = state.begin("a", "request", elicitation_id="a", on_activate=lambda: shown.append("a"))
    second = state.begin("b", "request", elicitation_id="b", on_activate=lambda: shown.append("b"))
    assert state.resolve_elsewhere("b")
    assert second.result() is _EXTERNALLY_RESOLVED
    assert not first.done() and shown == ["a"]
    state.resolve_verdict(_ApprovalVerdict.REFUSE)
    state.finish("a")
    assert shown == ["a"] and not state.pending


async def test_cancel_refuses_all_queued_approvals() -> None:
    state = _ApprovalState()
    first = state.begin("a", "request", elicitation_id="a")
    second = state.begin("b", "request", elicitation_id="b")
    state.cancel()
    assert first.result() is False and second.result() is False
    assert not state.pending


async def test_cancel_refuses_pending_approval_but_keeps_always_cache() -> None:
    state = _ApprovalState()
    state.remember_always("policy_a", "tool_call")
    future = state.begin("policy_b", "request")

    state.cancel()

    assert future.result() is False
    assert state.pending is False
    assert state.is_pre_approved("policy_a", "tool_call") is True
    # Cancelling with nothing pending is harmless.
    state.cancel()


async def test_resolve_elsewhere_ignores_other_elicitations() -> None:
    state = _ApprovalState()
    future = state.begin("policy_a", "request", elicitation_id="elicit_current")

    # An earlier card answered on the approval page or an abandoned prompt
    # expiring is not an answer to the card in front of the user.
    assert state.resolve_elsewhere("elicit_earlier") is False
    assert state.resolve_elsewhere("elicit_earlier") is False
    assert state.resolve_elsewhere("elicit_earlier") is False
    assert state.resolve_elsewhere("") is False

    assert state.pending is True
    assert not future.done()


@pytest.mark.parametrize(
    ("action", "approved"),
    [("accept", True), ("decline", False), ("cancel", False), (None, False)],
)
async def test_resolve_elsewhere_applies_the_carried_verdict(
    action: str | None, approved: bool
) -> None:
    state = _ApprovalState()
    future = state.begin("policy_a", "request", elicitation_id="elicit_current")

    assert state.resolve_elsewhere("elicit_current") is True

    from omnigent.repl._repl import _EXTERNALLY_RESOLVED

    assert future.result() is _EXTERNALLY_RESOLVED
    state.finish("elicit_current")
    assert state.pending is False
    assert state.is_pre_approved("policy_a", "request") is False


async def test_resolve_elsewhere_needs_a_known_elicitation_id() -> None:
    state = _ApprovalState()
    future = state.begin("policy_a", "request")

    assert state.resolve_elsewhere("elicit_any") is False
    assert not future.done()


async def test_resolve_elsewhere_is_idle_without_a_pending_approval() -> None:
    state = _ApprovalState()
    assert state.resolve_elsewhere("elicit_any") is False


@pytest.mark.parametrize(
    ("action", "reason", "label"),
    [
        ("accept", None, "approved elsewhere"),
        ("decline", None, "declined elsewhere"),
        ("cancel", None, "cancelled elsewhere"),
        (None, "unanswered", "expired unanswered · refused"),
        (None, None, "resolved elsewhere · no verdict recorded · refused"),
    ],
)
def test_resolved_elsewhere_label(action: str | None, reason: str | None, label: str) -> None:
    assert _resolved_elsewhere_label(action, reason) == label


# ── /help ────────────────────────────────────────────────────


class _Host:
    def __init__(self) -> None:
        self.outputs: list[object] = []

    def output(self, renderable: object) -> None:
        self.outputs.append(renderable)


class _Fmt:
    muted = "dim"
    accent = "cyan"


async def _help_text() -> str:
    host = _Host()
    await _cmd_help("", None, None, host, _Fmt())  # type: ignore[arg-type]
    console = Console(width=200, no_color=True, file=None)
    with console.capture() as cap:
        for renderable in host.outputs:
            console.print(renderable)
    return cap.get()


async def test_help_groups_commands_and_hides_aliases() -> None:
    text = await _help_text()
    lines = text.splitlines()

    for heading in ("Chat", "Context", "Display", "Diagnostics", "Help"):
        assert heading in [line.strip() for line in lines]
    for name in ("/new", "/switch", "/model", "/theme", "/logs", "/help", "/quit"):
        assert name in text
    # Aliases are accepted at the prompt but not listed.
    assert not any(line.split() and line.split()[0] in ("/?", "/exit") for line in lines)


async def test_help_lists_ungrouped_commands_under_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(COMMANDS, "/zzz-new", ("A brand new command", lambda *a: None))

    text = await _help_text()

    other = text.split("Other", 1)[1]
    assert "/zzz-new" in other and "A brand new command" in other


# ── /model helpers ───────────────────────────────────────────


def _key_provider(family: str, default_model: str | None) -> dict[str, object]:
    block: dict[str, object] = {
        "base_url": "https://api.example.com/v1",
        "api_key_ref": f"env:{family.upper()}_KEY",
    }
    if default_model is not None:
        block["models"] = {"default": default_model}
    return {"kind": "key", family: block}


def test_provider_default_model_prefers_anthropic_family() -> None:
    entry = _key_provider("anthropic", "claude-x")
    entry["openai"] = {
        "base_url": "https://api.example.com/v1",
        "api_key_ref": "env:OPENAI_KEY",
        "models": {"default": "gpt-x"},
    }

    assert _resolve_provider_default_model({"providers": {"mixed": entry}}, "mixed") == "claude-x"


def test_provider_default_model_falls_back_to_openai_family() -> None:
    config = {"providers": {"oa": _key_provider("openai", "gpt-x")}}

    assert _resolve_provider_default_model(config, "oa") == "gpt-x"


def test_provider_default_model_is_none_without_pin_or_provider() -> None:
    config = {"providers": {"bare": _key_provider("openai", None)}}

    assert _resolve_provider_default_model(config, "bare") is None
    assert _resolve_provider_default_model(config, "missing") is None
    assert _resolve_provider_default_model({}, "bare") is None


@pytest.fixture()
def stub_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a fixed anthropic catalog (tests disable the real catalog lookup)."""
    monkeypatch.setattr(
        "omnigent.onboarding.providers.get_chat_models",
        lambda provider: [SimpleNamespace(name="claude-known")] if provider == "anthropic" else [],
    )


def test_model_validation_accepts_catalog_models(stub_catalog: None) -> None:
    assert _model_validation_warning("anthropic/claude-known") is None


def test_model_validation_warns_for_unlisted_model_of_known_provider(stub_catalog: None) -> None:
    warning = _model_validation_warning("anthropic/definitely-not-a-real-model")

    assert warning is not None
    assert "isn't in the local model catalog" in warning
    assert "'anthropic/definitely-not-a-real-model'" in warning


def test_model_validation_skips_providers_without_a_catalog(stub_catalog: None) -> None:
    # An empty catalog means "nothing to validate against", not "unknown model".
    assert _model_validation_warning("openai/anything") is None


def test_model_validation_informs_for_unknown_provider_prefix(stub_catalog: None) -> None:
    warning = _model_validation_warning("gateway-only/some-model")

    assert warning is not None
    assert "isn't a catalog model" in warning
