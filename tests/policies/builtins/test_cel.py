"""Tests for the cel_policy builtin factory."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

pytest.importorskip("celpy", reason="cel-python not installed")

import celpy

from omnigent.policies.builtins.cel import (
    _PROGRAM_CACHE_SIZE,
    _compile,
    _validation_duration,
    _warn_non_decision,
    cel_policy,
    validate_cel_policy_params,
)
from omnigent.policies.function import FunctionPolicy, resolve_function_policy
from omnigent.policies.types import EvaluationContext
from omnigent.spec.types import (
    FunctionPolicySpec,
    FunctionRef,
    Phase,
    PhaseSelector,
    PolicyAction,
    StateUpdateAction,
)

pytestmark = pytest.mark.usefixtures("restore_recursion_limit")


@pytest.mark.parametrize(
    "value",
    [
        "0s",
        ".5s",
        "1.s",
        "-1h30m",
        "+2d4h5m6.25s",
        "1ms2us3ns",
        "315576000000s",
        "-315576000000s",
        5,
        timedelta(seconds=2),
    ],
)
def test_validation_duration_preserves_values(value: str | int | timedelta) -> None:
    """Validation retains CEL's units, fractions, sign, rounding and range boundaries."""
    assert _validation_duration(value) == celpy.celtypes.DurationType(value)


@pytest.mark.parametrize("value", ["", "+", "-", ".s", "1q", "1s!", "315576000001s"])
def test_validation_duration_rejects_invalid_values(value: str) -> None:
    """Malformed and out-of-range durations fail without the unsafe parser."""
    with pytest.raises(ValueError):
        _validation_duration(value)


# ── Map return: DENY ────────────────────────────────────────────


def test_deny_matching_tool_call() -> None:
    """Expression returning DENY map on tool_call match."""
    evaluate = cel_policy(
        expression=(
            'event.type == "tool_call" && event.data.name == "sys_os_shell"'
            ' ? {"result": "DENY", "reason": "Shell blocked."}'
            ' : {"result": "ALLOW"}'
        ),
    )
    result = evaluate(
        {
            "type": "tool_call",
            "data": {"name": "sys_os_shell", "arguments": {}},
        }
    )
    assert result == {"result": "DENY", "reason": "Shell blocked."}


def test_allow_non_matching_tool_call() -> None:
    """Non-matching tool call returns ALLOW."""
    evaluate = cel_policy(
        expression=(
            'event.type == "tool_call" && event.data.name == "sys_os_shell"'
            ' ? {"result": "DENY", "reason": "Shell blocked."}'
            ' : {"result": "ALLOW"}'
        ),
    )
    result = evaluate(
        {
            "type": "tool_call",
            "data": {"name": "web_search", "arguments": {}},
        }
    )
    assert result == {"result": "ALLOW"}


def test_deny_with_fallback_reason() -> None:
    """Map without reason key uses the factory default."""
    evaluate = cel_policy(
        expression='{"result": "DENY"}',
        reason="Factory default.",
    )
    result = evaluate({"type": "request"})
    assert result == {"result": "DENY", "reason": "Factory default."}


def test_deny_with_custom_reason() -> None:
    """Map with reason key overrides the factory default."""
    evaluate = cel_policy(
        expression='{"result": "DENY", "reason": "Custom."}',
        reason="Factory default.",
    )
    result = evaluate({"type": "request"})
    assert result == {"result": "DENY", "reason": "Custom."}


# ── Map return: ASK ─────────────────────────────────────────────


def test_ask_verdict() -> None:
    """Expression returning ASK parks for user approval."""
    evaluate = cel_policy(
        expression=(
            'event.type == "tool_call"'
            ' ? {"result": "ASK", "reason": "Approve this?"}'
            ' : {"result": "ALLOW"}'
        ),
    )
    result = evaluate({"type": "tool_call", "data": {"name": "x"}})
    assert result == {"result": "ASK", "reason": "Approve this?"}


def test_ask_with_fallback_reason() -> None:
    """ASK without reason in map uses factory default."""
    evaluate = cel_policy(
        expression='{"result": "ASK"}',
        reason="Please approve.",
    )
    result = evaluate({"type": "request"})
    assert result == {"result": "ASK", "reason": "Please approve."}


# ── Map return: ALLOW ───────────────────────────────────────────


def test_allow_explicit() -> None:
    """Explicit ALLOW map passes through without reason."""
    evaluate = cel_policy(expression='{"result": "ALLOW"}')
    result = evaluate({"type": "request"})
    assert result == {"result": "ALLOW"}


@pytest.mark.parametrize("action", ["set", "increment", "delete", "append"])
@pytest.mark.parametrize(
    "key",
    ["_policy_test", "subagent_cost_ask_approved_usd", "subagent_cost_over_budget_approved_usd"],
)
def test_state_updates_reject_runtime_namespace(action: str, key: str) -> None:
    evaluate = cel_policy(
        expression=(
            '{"result": "ALLOW", "state_updates": ['
            '{"key": "counter", "action": "increment", "value": 1},'
            '{"key": event.data.key, "action": "' + action + '", "value": 1}]}'
        )
    )
    with pytest.raises(ValueError, match="reserved keys"):
        evaluate({"type": "tool_call", "data": {"key": key}})


def test_state_updates_pass_through_as_plain_python_values() -> None:
    """CEL maps may return canonical state_updates for conversation state."""
    evaluate = cel_policy(
        expression=(
            "{"
            '"result": "ALLOW",'
            '"state_updates": ['
            '{"key": "risk", "action": "increment", "value": 2},'
            '{"key": "last_tool", "action": "set", "value": event.data.name},'
            '{"key": "weight", "action": "set", "value": 1.5},'
            '{"key": "seen_tools", "action": "append", "value": ["shell", true, null]},'
            '{"key": "raw", "action": "set", "value": b"abc"}'
            "]"
            "}"
        )
    )

    result = evaluate({"type": "tool_call", "data": {"name": "sys_os_shell"}})

    assert result == {
        "result": "ALLOW",
        "state_updates": [
            {"key": "risk", "action": "increment", "value": 2},
            {"key": "last_tool", "action": "set", "value": "sys_os_shell"},
            {"key": "weight", "action": "set", "value": 1.5},
            {"key": "seen_tools", "action": "append", "value": ["shell", True, None]},
            {"key": "raw", "action": "set", "value": b"abc"},
        ],
    }


@pytest.mark.asyncio
async def test_state_updates_coerce_through_function_policy() -> None:
    """The policy engine sees CEL state_updates as typed state mutations."""
    spec = FunctionPolicySpec(
        name="cel_state",
        on=[PhaseSelector(phase=Phase.TOOL_CALL, tool_name=None)],
    )
    policy = FunctionPolicy(
        spec,
        cel_policy(
            expression=(
                "{"
                '"result": "ALLOW",'
                '"state_updates": ['
                '{"key": "call_count", "action": "increment", "value": 1},'
                '{"key": "last_decision", "action": "set", "value": "allowed"}'
                "]"
                "}"
            )
        ),
    )

    result = await policy.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_os_shell",
            content={"name": "sys_os_shell"},
        ),
        {},
    )

    assert result.action is PolicyAction.ALLOW
    assert result.state_updates is not None
    assert [(u.key, u.action, u.value) for u in result.state_updates] == [
        ("call_count", StateUpdateAction.INCREMENT, 1),
        ("last_decision", StateUpdateAction.SET, "allowed"),
    ]


def test_state_updates_must_be_a_list() -> None:
    """Malformed CEL state_updates reports the authoring error."""
    evaluate = cel_policy(expression='{"result": "ALLOW", "state_updates": "bad"}')

    with pytest.raises(TypeError, match="state_updates must be a list"):
        evaluate({"type": "request"})


# ── Abstain (non-map returns) ───────────────────────────────────


@pytest.mark.parametrize(
    ("expression", "expected_fragment"),
    [
        ('event.type == "tool_call"', "BoolType instead of a map"),
        ('"DENY"', "StringType instead of a map"),
        ('{"result": "BLOCK"}', "StringType result other than DENY, ASK or ALLOW"),
    ],
)
def test_non_decision_return_abstains_with_one_warning(
    expression: str, expected_fragment: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Non-decision returns abstain and warn once, though engines rebuild per event."""
    _warn_non_decision.cache_clear()
    with caplog.at_level("WARNING", logger="omnigent.policies.builtins.cel"):
        for _ in range(2):
            evaluate = cel_policy(expression=expression)
            assert evaluate({"type": "tool_call", "data": {"name": "sys_os_shell"}}) is None
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 1
    assert expected_fragment in warnings[0]
    assert expression in warnings[0]


def test_non_decision_warning_omits_event_content(caplog: pytest.LogCaptureFixture) -> None:
    """A result echoed from the event is reported by type, never by value."""
    _warn_non_decision.cache_clear()
    evaluate = cel_policy(expression="event.data")
    with caplog.at_level("WARNING", logger="omnigent.policies.builtins.cel"):
        assert evaluate({"type": "tool_call", "data": {"result": "synthetic_secret"}}) is None
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 1
    assert "synthetic_secret" not in warnings[0].lower()


def test_mixed_outcome_expression_still_decides_after_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A warning for one event does not stop later events from getting a verdict."""
    _warn_non_decision.cache_clear()
    evaluate = cel_policy(expression='event.type == "tool_call" ? {"result": "DENY"} : false')
    with caplog.at_level("WARNING", logger="omnigent.policies.builtins.cel"):
        assert evaluate({"type": "request", "data": "hi"}) is None
        assert evaluate({"type": "tool_call", "data": {"name": "x"}})["result"] == "DENY"
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 1
    assert "abstained" in warnings[0]


@pytest.mark.parametrize("expression", ["null", '{"reason": "no verdict"}'])
def test_documented_abstain_returns_do_not_warn(
    expression: str, caplog: pytest.LogCaptureFixture
) -> None:
    """``null`` and a map without ``result`` are deliberate abstains."""
    _warn_non_decision.cache_clear()
    evaluate = cel_policy(expression=expression)
    with caplog.at_level("WARNING", logger="omnigent.policies.builtins.cel"):
        assert evaluate({"type": "request"}) is None
    assert caplog.records == []


# ── CEL features ────────────────────────────────────────────────


def test_string_contains() -> None:
    """CEL string methods work."""
    evaluate = cel_policy(
        expression=(
            'event.type == "request" && event.data.contains("SECRET")'
            ' ? {"result": "DENY", "reason": "Secret detected."}'
            ' : {"result": "ALLOW"}'
        ),
    )
    assert evaluate({"type": "request", "data": "my SECRET key"}) == {
        "result": "DENY",
        "reason": "Secret detected.",
    }
    assert evaluate({"type": "request", "data": "normal"}) == {"result": "ALLOW"}


def test_request_dict_data_projected_to_user_text() -> None:
    """A request-phase ``data`` dict is projected to ``user_content`` for CEL.

    Regression for #2906: the web input gate now passes REQUEST ``data`` as
    ``{"user_content", "attachments"}``. String CEL expressions authored for the
    request phase (e.g. ``event.data.contains(...)``) must keep matching — a raw
    map would now fail closed on string-operation errors, denying the request
    instead of evaluating the user's text.
    """
    evaluate = cel_policy(
        expression=(
            'event.type == "request" && event.data.contains("SECRET")'
            ' ? {"result": "DENY", "reason": "Secret detected."}'
            ' : {"result": "ALLOW"}'
        ),
    )
    # Structured dict shape with the secret in user_content → still DENY.
    assert evaluate(
        {"type": "request", "data": {"user_content": "my SECRET key", "attachments": []}}
    ) == {"result": "DENY", "reason": "Secret detected."}
    # Clean structured dict → ALLOW (not a crash / abstain).
    assert evaluate(
        {"type": "request", "data": {"user_content": "normal", "attachments": []}}
    ) == {"result": "ALLOW"}


def test_in_list() -> None:
    """CEL ``in`` operator works."""
    evaluate = cel_policy(
        expression=(
            'event.type == "tool_call" && event.data.name in ["rm", "drop"]'
            ' ? {"result": "DENY", "reason": "Blocked."}'
            ' : {"result": "ALLOW"}'
        ),
    )
    assert evaluate({"type": "tool_call", "data": {"name": "drop"}}) == {
        "result": "DENY",
        "reason": "Blocked.",
    }
    assert evaluate({"type": "tool_call", "data": {"name": "read"}}) == {
        "result": "ALLOW",
    }


# ── Error handling ──────────────────────────────────────────────


def test_eval_error_denies() -> None:
    """CEL evaluation errors return an explicit denial."""
    evaluate = cel_policy(
        expression='event.nonexistent == "x" ? {"result": "DENY"} : {"result": "ALLOW"}'
    )
    assert evaluate({"type": "request", "data": "hello"}) == {
        "result": "DENY",
        "reason": "CEL policy evaluation failed.",
    }


@pytest.mark.parametrize(
    "expression",
    [
        " || ".join(["event.missing_field"] * 64),
        " && ".join(["event.missing_field"] * 64),
        "event.data.records.exists(record, record.missing_field)",
        "event.data.records.all(record, record.missing_field)",
    ],
    ids=["or", "and", "exists", "all"],
)
def test_logical_error_chains_have_bounded_representations(
    expression: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested logical failures must not recursively embed earlier error text."""
    error_repr = celpy.CELEvalError.__repr__

    def checked_repr(error: celpy.CELEvalError) -> str:
        text = error_repr(error)
        assert len(text) < 1024, "CEL error representation grew beyond a bounded diagnostic"
        return text

    # Fail before allocating a large string if recursive rendering regresses.
    monkeypatch.setattr(celpy.CELEvalError, "__repr__", checked_repr)
    evaluate = cel_policy(expression=expression)

    assert evaluate({"type": "tool_call", "data": {"records": [{} for _ in range(64)]}}) == {
        "result": "DENY",
        "reason": "CEL policy evaluation failed.",
    }


@pytest.mark.parametrize("operator", ["||", "&&"])
@pytest.mark.parametrize(
    ("left", "right", "disjunction", "conjunction"),
    [
        ("true", "true", True, True),
        ("true", "false", True, False),
        ("false", "true", True, False),
        ("false", "false", False, False),
        ("true", "event.missing_field", True, None),
        ("event.missing_field", "true", True, None),
        ("false", "event.missing_field", None, False),
        ("event.missing_field", "false", None, False),
        ("event.missing_field", "event.missing_field", None, None),
        ("1", "2", None, None),
        ('"text"', "null", None, None),
    ],
)
def test_logical_operators_preserve_boolean_and_error_semantics(
    operator: str,
    left: str,
    right: str,
    disjunction: bool | None,
    conjunction: bool | None,
) -> None:
    """Decisive booleans suppress errors; unresolved evaluations deny."""
    evaluate = cel_policy(
        expression=f'({left} {operator} {right}) ? {{"result": "DENY"}} : {{"result": "ALLOW"}}'
    )
    result = evaluate({"type": "tool_call"})
    expected = disjunction if operator == "||" else conjunction

    if expected is None:
        assert result == {"result": "DENY", "reason": "CEL policy evaluation failed."}
    elif expected:
        assert result == {"result": "DENY", "reason": "Denied by policy."}
    else:
        assert result == {"result": "ALLOW"}


def test_cel_error_repr_does_not_render_arguments() -> None:
    """Error arguments can contain large values and nested exceptions."""

    class Unrenderable:
        def __repr__(self) -> str:
            pytest.fail("CEL error representation rendered its arguments")

    error = celpy.CELEvalError(Unrenderable())
    error.line, error.column = 3, 7

    assert repr(error) == "CELEvalError(line=3, column=7)"


def test_invalid_syntax_raises() -> None:
    """Invalid CEL syntax is rejected at compile time."""
    with pytest.raises(ValueError, match="CEL"):
        cel_policy(expression="event.type ==== bad")


def test_llm_client_stripped_from_cel_event() -> None:
    """llm_client is dropped before json_to_cel; the expression still evaluates."""

    class _FakeLLMClient:
        pass

    evaluate = cel_policy(expression='{"result": "DENY"}')
    # The engine injects llm_client (a live object) into every real event.
    # CEL expressions cannot use it and json_to_cel cannot convert it, so it
    # is stripped before marshalling. The expression must evaluate normally.
    result = evaluate({"type": "request", "llm_client": _FakeLLMClient()})  # type: ignore[typeddict-unknown-key]
    assert result == {"result": "DENY", "reason": "Denied by policy."}


# ── Compiled-program cache ──────────────────────────────────────


@pytest.fixture
def parse_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Start from an empty program cache and record every CEL parse."""
    calls: list[str] = []
    real_compile = celpy.Environment.compile

    def counting_compile(self: object, text: str) -> object:
        calls.append(text)
        return real_compile(self, text)

    monkeypatch.setattr(celpy.Environment, "compile", counting_compile)
    _compile.cache_clear()
    yield calls
    _compile.cache_clear()


def _resolve(expression: str) -> FunctionPolicy:
    """Instantiate a CEL policy the way each engine build does."""
    return resolve_function_policy(
        FunctionPolicySpec(
            name="cel",
            on=[PhaseSelector(phase=Phase.TOOL_CALL, tool_name=None)],
            function=FunctionRef(
                path="omnigent.policies.builtins.cel.cel_policy",
                arguments={"expression": expression},
            ),
        )
    )


def test_expression_parsed_once_across_engine_builds(parse_calls: list[str]) -> None:
    """Rebuilding policies reuses the parsed program; a new expression parses once."""
    shell = 'event.data.name == "sys_os_shell" ? {"result": "DENY"} : {"result": "ALLOW"}'
    other = '{"result": "ASK", "reason": "Approve?"}'
    event = {"type": "tool_call", "data": {"name": "sys_os_shell"}}

    for _ in range(5):
        assert _resolve(shell)._callable(event) == {
            "result": "DENY",
            "reason": "Denied by policy.",
        }
    assert parse_calls == [shell]

    for _ in range(3):
        assert _resolve(other)._callable(event) == {"result": "ASK", "reason": "Approve?"}
    assert parse_calls == [shell, other]


def test_invalid_expression_raises_on_every_build(parse_calls: list[str]) -> None:
    """Parse errors are not cached: each build re-parses and raises the same error."""
    messages = []
    for _ in range(2):
        with pytest.raises(ValueError, match="CEL policy: compile error") as exc_info:
            cel_policy(expression="event.type ==== bad")
        messages.append(str(exc_info.value))
    assert messages[0] == messages[1]
    assert len(parse_calls) == 2


def test_program_cache_is_bounded(parse_calls: list[str]) -> None:
    """Distinct expressions beyond the bound evict the least recently used."""
    for i in range(_PROGRAM_CACHE_SIZE + 5):
        cel_policy(expression=f'{{"result": "ALLOW", "reason": "{i}"}}')
    assert _compile.cache_info().currsize == _PROGRAM_CACHE_SIZE

    cel_policy(expression='{"result": "ALLOW", "reason": "0"}')
    assert len(parse_calls) == _PROGRAM_CACHE_SIZE + 6


def test_cached_build_keeps_celpy_recursion_limit(parse_calls: list[str]) -> None:
    """A cache hit still applies the recursion limit deep expressions need."""
    nested = "(" * 30 + '{"result": "DENY"}' + ")" * 30
    original = sys.getrecursionlimit()
    try:
        cel_policy(expression=nested)
        sys.setrecursionlimit(1000)
        evaluate = cel_policy(expression=nested)
        assert evaluate({"type": "tool_call"}) == {"result": "DENY", "reason": "Denied by policy."}
    finally:
        sys.setrecursionlimit(original)
    assert parse_calls == [nested]


def test_shared_program_evaluates_concurrently() -> None:
    """Threads sharing one cached program get results for their own events."""
    evaluate = cel_policy(
        expression=(
            'event.data.name.startsWith("deny_")'
            ' ? {"result": "DENY", "reason": event.data.name}'
            ' : {"result": "ALLOW", "state_updates":'
            ' [{"key": "last", "action": "set", "value": event.data.name}]}'
        )
    )

    def run(i: int) -> tuple[int, object]:
        name = f"deny_{i}" if i % 2 else f"tool_{i}"
        return i, evaluate({"type": "tool_call", "data": {"name": name}})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, range(400)))

    for i, result in results:
        if i % 2:
            assert result == {"result": "DENY", "reason": f"deny_{i}"}
        else:
            assert result == {
                "result": "ALLOW",
                "state_updates": [{"key": "last", "action": "set", "value": f"tool_{i}"}],
            }


@pytest.mark.parametrize(
    ("expression", "data"),
    [
        ('event.data.value < 1.5 ? {"result": "DENY"} : {"result": "ALLOW"}', {"value": 1}),
        ('event.data.missing == "blocked" ? {"result": "DENY"} : {"result": "ALLOW"}', {}),
        (
            'event.data.value.contains("blocked") ? {"result": "DENY"} : {"result": "ALLOW"}',
            {"value": 1},
        ),
        ('{"result": event.data.missing == "blocked" ? "DENY" : "ALLOW"}', {}),
        ('{"result": "ALLOW", event.data.missing: "unused"}', {}),
        (
            '{"result": "ALLOW", "reason": event.data.missing == "blocked" ? "Denied." : "OK"}',
            {},
        ),
        (
            '{"result": "ALLOW", "state_updates": [{"key": "count", "action": "set", '
            '"value": event.data.missing == "blocked" ? 1 : 2}]}',
            {},
        ),
    ],
    ids=[
        "int-double-comparison",
        "missing-field",
        "string-operation",
        "returned-error-verdict",
        "returned-error-key",
        "returned-error-reason",
        "returned-error-state-update",
    ],
)
def test_evaluation_errors_deny_and_log_warning(
    expression: str,
    data: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CEL evaluation failures deny instead of abstaining to ALLOW."""
    evaluate = cel_policy(expression=expression)

    with caplog.at_level(logging.WARNING, logger="omnigent.policies.builtins.cel"):
        result = evaluate({"type": "tool_call", "data": data})

    assert result == {"result": "DENY", "reason": "CEL policy evaluation failed."}
    assert "CEL policy evaluation" in caplog.text


def test_large_unread_result_field_does_not_deny(caplog: pytest.LogCaptureFixture) -> None:
    """Extra output fields do not consume the error scan budget."""
    evaluate = cel_policy(expression='{"result": "ALLOW", "extra": event.data.extra}')

    with caplog.at_level(logging.WARNING, logger="omnigent.policies.builtins.cel"):
        result = evaluate({"type": "tool_call", "data": {"extra": [0] * 60_001}})

    assert result == {"result": "ALLOW"}
    assert caplog.records == []


def test_large_valid_state_updates_do_not_exhaust_error_scan_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """State updates are checked while they are converted, without a size-based denial."""
    evaluate = cel_policy(expression='{"result": "ALLOW", "state_updates": event.data.updates}')
    updates = [{"key": "count", "action": "set", "value": 1} for _ in range(60_001)]

    with caplog.at_level(logging.WARNING, logger="omnigent.policies.builtins.cel"):
        result = evaluate({"type": "tool_call", "data": {"updates": updates}})

    assert result is not None
    assert result["result"] == "ALLOW"
    assert len(result["state_updates"]) == len(updates)
    assert caplog.records == []


def test_unsupported_value_in_unused_field_does_not_deny(caplog: pytest.LogCaptureFixture) -> None:
    """A value CEL cannot represent only affects expressions that read it."""
    evaluate = cel_policy(expression='{"result": "ALLOW"}')

    with caplog.at_level(logging.WARNING, logger="omnigent.policies.builtins.cel"):
        result = evaluate({"type": "tool_call", "data": {"name": "t", "extra": object()}})

    assert result == {"result": "ALLOW"}
    assert caplog.records == []


@pytest.mark.parametrize(
    "expression",
    [
        'event.data.extra == "x" ? {"result": "ALLOW"} : {"result": "ALLOW"}',
        '{"result": "ALLOW", "reason": event.data.extra}',
        'event.data.items.exists(i, i == "x") ? {"result": "ALLOW"} : {"result": "ALLOW"}',
    ],
    ids=["compared", "returned", "nested-in-list"],
)
def test_unsupported_value_that_is_read_still_denies(expression: str) -> None:
    """Reading an unrepresentable value is an evaluation error, which fails closed."""
    evaluate = cel_policy(expression=expression)

    result = evaluate({"type": "tool_call", "data": {"extra": object(), "items": [object()]}})

    assert result == {"result": "DENY", "reason": "CEL policy evaluation failed."}


def test_tool_specific_expression_denies_on_event_without_that_field() -> None:
    """A phase-specific expression that errors on another phase fails closed there."""
    evaluate = cel_policy(
        expression='event.data.name == "blocked" ? {"result": "DENY"} : {"result": "ALLOW"}'
    )

    assert evaluate({"type": "response", "data": "Done."}) == {
        "result": "DENY",
        "reason": "CEL policy evaluation failed.",
    }


def test_phase_guarded_expression_decides_each_phase() -> None:
    """Guarding the phase keeps the expression's own decision on other phases."""
    evaluate = cel_policy(
        expression=(
            'event.type == "tool_call" && event.data.name == "blocked" '
            '? {"result": "DENY"} : {"result": "ALLOW"}'
        )
    )

    assert evaluate({"type": "response", "data": "Done."}) == {"result": "ALLOW"}
    assert evaluate({"type": "tool_call", "data": {"name": "ok"}}) == {"result": "ALLOW"}
    assert evaluate({"type": "tool_call", "data": {"name": "blocked"}}) == {
        "result": "DENY",
        "reason": "Denied by policy.",
    }


def test_creation_rejects_expression_that_errors_on_another_phase() -> None:
    """New policies must guard phase-specific fields, so they never meet a shape they lack."""
    unguarded = 'event.data.name == "blocked" ? {"result": "DENY"} : {"result": "ALLOW"}'
    guarded = 'event.type == "tool_call" && event.data.name == "blocked" ? null : null'

    assert validate_cel_policy_params({"expression": unguarded}) is not None
    assert validate_cel_policy_params({"expression": guarded}) is None
