"""Tests for the policy registry and built-in policy discovery.

Verifies that :func:`load_registry` discovers built-in modules,
:func:`get_registry` returns the entries, and
:func:`validate_factory_params` correctly validates against
declared schemas.
"""

from __future__ import annotations

import subprocess
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.policies.builtins import cel
from omnigent.policies.function import resolve_function_policy
from omnigent.policies.registry import (
    get_entry,
    get_params_schema,
    get_registry,
    is_registered_handler,
    load_registry,
    validate_factory_params,
)
from omnigent.spec.types import FunctionPolicySpec, FunctionRef

_CEL_HANDLER = "omnigent.policies.builtins.cel.cel_policy"
# OR-chained tool-name checks read tool-call fields on events that lack them.
_UNGUARDED_TOOL_NAME_CHAIN = (
    "("
    + " || ".join(f'event.data.name == "tool_{index}"' for index in range(64))
    + ') ? {"result": "DENY"} : {"result": "ALLOW"}'
)

# ── load_registry + get_registry ────────────────────────────────────────────


def test_load_registry_discovers_builtins() -> None:
    """``load_registry`` finds entries from the built-in safety module.

    The safety module declares entries including max_tool_calls_per_session
    and ask_on_os_tools.
    """
    load_registry()
    entries = get_registry()

    assert len(entries) >= 2
    handlers = {e.handler for e in entries}
    assert "omnigent.policies.builtins.safety.max_tool_calls_per_session" in handlers
    assert "omnigent.policies.builtins.safety.ask_on_os_tools" in handlers


def test_registry_entries_have_correct_kind() -> None:
    """Each entry declares ``kind`` as ``"callable"`` or ``"factory"``."""
    load_registry()
    by_handler = {e.handler: e for e in get_registry()}
    assert (
        by_handler["omnigent.policies.builtins.safety.max_tool_calls_per_session"].kind
        == "factory"
    )
    assert by_handler["omnigent.policies.builtins.safety.ask_on_os_tools"].kind == "callable"


def test_registry_entries_have_descriptions() -> None:
    """Every entry has a non-empty description."""
    load_registry()
    for entry in get_registry():
        assert entry.description, f"Entry {entry.handler} has no description"


# ── get_params_schema ───────────────────────────────────────────────────────


def test_get_params_schema_returns_schema() -> None:
    """``get_params_schema`` returns the schema for a factory callable."""
    load_registry()
    schema = get_params_schema("omnigent.policies.builtins.safety.max_tool_calls_per_session")

    assert schema is not None
    assert schema["type"] == "object"
    assert "limit" in schema["properties"]
    assert schema["properties"]["limit"]["type"] == "integer"


def test_blast_radius_schema_explains_configuration() -> None:
    """The UI explains how the three blast-radius settings interact."""
    load_registry()
    schema = get_params_schema("omnigent.policies.builtins.orchestration.blast_radius")

    assert schema is not None
    assert schema["properties"]["gate_pushes"]["description"] == (
        "Controls recoverable risky commands such as ordinary pushes, scoped recursive deletes, "
        "PR merges, and deployments. True applies risky_action; false allows them without "
        "prompting. Catastrophic commands are always denied."
    )
    assert schema["properties"]["risky_action"] == {
        "type": "string",
        "enum": ["ASK", "DENY"],
        "description": (
            "Action when gate_pushes is true: ASK prompts the user before running the command; "
            "DENY blocks it immediately. This setting never weakens catastrophic-command denial."
        ),
        "default": "ASK",
    }
    assert schema["properties"]["deny_reason"]["description"] == (
        "Message shown when the policy returns DENY, including catastrophic commands and "
        "recoverable commands blocked by risky_action=DENY."
    )


def test_get_params_schema_none_for_direct_callable() -> None:
    """``get_params_schema`` returns ``None`` for a direct (non-factory) callable."""
    load_registry()
    schema = get_params_schema("omnigent.policies.builtins.safety.ask_on_os_tools")

    assert schema is None


def test_get_params_schema_none_for_unknown() -> None:
    """``get_params_schema`` returns ``None`` for an unregistered handler."""
    load_registry()
    assert get_params_schema("nonexistent.module.func") is None


# ── validate_factory_params ─────────────────────────────────────────────────


def test_validate_valid_params() -> None:
    """Valid params pass validation."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        {"limit": 5},
    )
    assert error is None


def test_validate_missing_required_param_with_default_is_ok() -> None:
    """A required param with a default passes when omitted."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        {},
    )
    # "limit" is required but has default=100, so {} is valid.
    assert error is None


def test_validate_wrong_type() -> None:
    """A param with the wrong type returns an error."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        {"limit": "not_a_number"},
    )
    assert error is not None
    assert "integer" in error


def test_validate_unknown_param() -> None:
    """An unknown param key returns an error."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        {"limit": 5, "bogus": True},
    )
    assert error is not None
    assert "bogus" in error


def test_validate_params_on_no_schema_callable() -> None:
    """Passing params to a callable with no schema returns an error."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.ask_on_os_tools",
        {"unexpected": 1},
    )
    assert error is not None
    assert "does not accept" in error


def test_validate_none_params_on_no_schema() -> None:
    """``None`` params on a callable with no schema passes."""
    load_registry()
    error = validate_factory_params(
        "omnigent.policies.builtins.safety.ask_on_os_tools",
        None,
    )
    assert error is None


def test_validate_skips_unknown_handler() -> None:
    """Unknown handlers pass validation (custom policies without registry entry)."""
    load_registry()
    error = validate_factory_params(
        "custom.package.my_policy",
        {"anything": "goes"},
    )
    assert error is None


@pytest.mark.usefixtures("restore_recursion_limit")
@pytest.mark.parametrize(
    ("expression", "failing_phase"),
    [
        (_UNGUARDED_TOOL_NAME_CHAIN, "request"),
        ('event.type == "tool_call" && event.data.arguments.command == "rm"', "tool_call"),
        ('event.type == "tool_result" && event.data.missing == "x"', "tool_result"),
        ('event.type == "response" && event.data.missing == "x"', "response"),
        ('event.type == "llm_request" && event.data.missing == "x"', "llm_request"),
        ('event.type == "llm_response" && event.data.missing == "x"', "llm_response"),
        ('{"result": event.data.name == "sys_os_shell" ? "DENY" : "ALLOW"}', "request"),
        (
            '{"state_updates": [{"key": "count", "action": "set", "value": event.data.name}]}',
            "request",
        ),
        ('int(1e309) > 0 ? {"result": "DENY"} : null', "request"),
        ('"%100s" % "x"', "request"),
    ],
    ids=[
        "unguarded-tool-name-chain",
        "missing-tool-argument",
        "tool-result",
        "response",
        "llm-request",
        "llm-response",
        "error-inside-result-map",
        "error-inside-state-update-list",
        "numeric-overflow",
        "python-string-formatting",
    ],
)
def test_validate_cel_rejects_expression_failing_on_a_phase(
    expression: str, failing_phase: str
) -> None:
    """A CEL expression that fails on one event type is rejected, naming that type."""
    load_registry()
    error = validate_factory_params(_CEL_HANDLER, {"expression": expression})
    assert error is not None
    assert f"fails to evaluate a {failing_phase} event" in error


@pytest.mark.usefixtures("restore_recursion_limit")
def test_validate_cel_rejects_too_deeply_nested_expression() -> None:
    """Exhausting the evaluator's recursion limit is a validation error, not a crash."""
    load_registry()
    error = validate_factory_params(_CEL_HANDLER, {"expression": "(" * 2000 + "true" + ")" * 2000})
    assert error is not None
    assert "nested too deeply to evaluate a request event" in error


@pytest.mark.usefixtures("restore_recursion_limit")
def test_validate_cel_rejects_syntax_error() -> None:
    """A CEL syntax error is reported when the policy is created."""
    load_registry()
    error = validate_factory_params(_CEL_HANDLER, {"expression": "event.type ==== bad"})
    assert error is not None
    assert "compile error" in error


@pytest.mark.usefixtures("restore_recursion_limit")
@pytest.mark.parametrize(
    "expression",
    [
        'event.type == "tool_call" && event.data.name == "sys_os_shell"'
        ' ? {"result": "DENY"} : {"result": "ALLOW"}',
        'event.type == "tool_call" && event.data.name == "sys_os_shell"'
        ' && event.data.arguments.command.contains("rm") ? {"result": "DENY"} : null',
        "event.target == 'sys_os_shell' ? {'result': 'DENY'} : null",
        'event.type == "request" && event.data.contains("secret") ? {"result": "DENY"} : null',
        'event.context.usage.total_cost_usd > 5.0 ? {"result": "ASK"} : null',
        'event.context.actor.run_as.endsWith("@example.com") ? null : {"result": "DENY"}',
        "has(event.session_state.count) && event.session_state.count > 5"
        ' ? {"result": "DENY"} : null',
        'event.type == "tool_call" && ' + _UNGUARDED_TOOL_NAME_CHAIN,
        '"tool" in [' + ",".join(f'"tool_{index}"' for index in range(500)) + "]",
        '4 % 2 == 0 ? {"result": "ALLOW"} : null',
        '[1, 2].all(x, [3, 4].exists(y, x + y > 0)) ? {"result": "ALLOW"} : null',
        'duration("1h30m").getMinutes() == 90 ? {"result": "ALLOW"} : 1 / 0',
        'type(duration("1s")) == duration ? null : 1 / 0',
        '[duration("1s")].all(value, type(value) == duration) ? null : 1 / 0',
        "[1].all(duration, duration == 1) ? null : 1 / 0",
    ],
    ids=[
        "guarded-tool-name",
        "guarded-tool-argument",
        "tool-target",
        "request-text",
        "session-cost",
        "actor",
        "guarded-session-state",
        "guarded-long-chain",
        "large-membership-list",
        "numeric-remainder",
        "nested-macro-bindings",
        "duration-units",
        "duration-type",
        "duration-type-in-macro",
        "duration-shadowed-in-macro",
    ],
)
def test_validate_cel_accepts_expression_evaluating_on_every_phase(expression: str) -> None:
    """Guarded expressions and engine-provided context fields pass the dry run."""
    load_registry()
    assert validate_factory_params(_CEL_HANDLER, {"expression": expression}) is None


@pytest.mark.usefixtures("restore_recursion_limit")
@pytest.mark.parametrize("macro", ["map", "filter", "all", "exists", "exists_one"])
def test_validate_cel_aborts_nested_macros(macro: str) -> None:
    """Nested macro work cannot reset the budget or suppress its exception."""
    load_registry()
    values = "[" + ",".join(str(index) for index in range(12)) + "]"
    expression = "false" if macro.startswith("exists") else "true"
    for depth in range(4):
        expression = f"{values}.{macro}(item_{depth}, {expression})"
        if macro == "filter":
            expression += ".size() > 0"
    if macro == "map":
        expression += ".size() > 0"
    error = validate_factory_params(
        _CEL_HANDLER, {"expression": f"({expression}) || true ? null : null"}
    )
    assert error is not None
    assert "validation work limit on a request event" in error


@pytest.mark.usefixtures("restore_recursion_limit")
@pytest.mark.parametrize(
    ("seed", "step"),
    [('"x"', "acc + acc"), ("[0]", "acc + acc"), ("[0]", "[acc, acc]")],
    ids=["string", "flat-list", "shared-nested-list"],
)
def test_validate_cel_bounds_intermediate_values(seed: str, step: str) -> None:
    """A short reduction must not grow large values before exhausting AST steps."""
    load_registry()
    values = "[" + ",".join("0" for _ in range(20)) + "]"
    error = validate_factory_params(
        _CEL_HANDLER, {"expression": f"{values}.reduce(acc, item, {seed}, {step})"}
    )
    assert error is not None
    assert "validation work limit on a request event" in error


@pytest.mark.usefixtures("restore_recursion_limit")
def test_validate_cel_shares_budget_across_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even cheap phases must spend from one request-wide budget."""
    load_registry()
    # One null evaluation plus result inspection takes eleven interpreter steps.
    monkeypatch.setattr(cel, "_MAX_VALIDATION_STEPS", 15)
    error = validate_factory_params(_CEL_HANDLER, {"expression": "null"})
    assert error is not None
    assert "validation work limit on a tool_call event" in error


@pytest.mark.usefixtures("restore_recursion_limit")
def test_validate_cel_budget_is_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cached programs do not retain exhausted budgets or limit runtime evaluation."""
    load_registry()
    params = {"expression": 'event.type == "tool_call" ? {"result": "DENY"} : null'}
    monkeypatch.setattr(cel, "_MAX_VALIDATION_STEPS", 0)
    assert "validation work limit" in (validate_factory_params(_CEL_HANDLER, params) or "")
    policy = cel.cel_policy(**params)
    assert policy({"type": "tool_call"}) == {"result": "DENY", "reason": "Denied by policy."}
    monkeypatch.setattr(cel, "_MAX_VALIDATION_STEPS", 1_000)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(lambda _: validate_factory_params(_CEL_HANDLER, params), range(4))
        )
    assert results == [None] * 4


@pytest.mark.usefixtures("restore_recursion_limit")
@pytest.mark.parametrize("extra", [0, 1])
def test_validate_cel_source_length_boundary(extra: int) -> None:
    """Cap source before parsing as well as work during evaluation."""
    load_registry()
    expression = "null".ljust(cel._MAX_VALIDATION_SOURCE_LENGTH + extra)
    error = validate_factory_params(_CEL_HANDLER, {"expression": expression})
    if extra:
        assert error is not None
        assert "expression exceeds 16384 characters" in error
    else:
        assert error is None


def test_validate_cel_rejects_malformed_duration_without_blocking() -> None:
    """Keep a parser regression's GIL-holding regex in a killable child process."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.policies.registry import load_registry, validate_factory_params\n"
            "load_registry()\n"
            "expression = 'duration(\"' + 'a' * 1024 + '!\") > duration(\"1s\") ? null : null'\n"
            f"error = validate_factory_params({_CEL_HANDLER!r}, {{'expression': expression}})\n"
            "assert error is not None, 'Malformed duration was accepted'\n"
            "assert 'fails to evaluate a request event' in error, error\n",
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


# ── is_registered_handler (allowlist) ──────────────────────────────


def test_is_registered_handler_true_for_builtin() -> None:
    """A built-in handler reports as registered."""
    load_registry()
    assert is_registered_handler("omnigent.policies.builtins.safety.ask_on_os_tools") is True


def test_is_registered_handler_false_for_injection_space() -> None:
    """An arbitrary importable callable is NOT registered.

    This is the core guard: ``subprocess.Popen`` is a real,
    importable callable, so only registry membership keeps it out.
    """
    load_registry()
    assert is_registered_handler("subprocess.Popen") is False
    assert is_registered_handler("builtins.exec") is False


def test_is_registered_handler_false_for_unregistered_first_party() -> None:
    """A first-party path that is not a registry entry is NOT registered.

    The registry check is exact: ``make_fixed_action_callable`` lives in
    the ``omnigent`` package but is not a browsable registry entry, so the
    write APIs (which enforce this check) reject it. Such handlers are
    reachable only via operator-run / declarative specs, not the
    user-facing write APIs.
    """
    load_registry()
    assert is_registered_handler("omnigent.policies.function.make_fixed_action_callable") is False


def test_is_registered_handler_includes_extra_modules() -> None:
    """Admin-configured ``policy_modules`` extend the allowlist.

    A handler declared by an extra module's ``POLICY_REGISTRY`` becomes
    registered — this is the supported path for custom handlers: an admin
    adds the module to ``policy_modules`` rather than naming an arbitrary
    callable at the API.
    """
    # The built-in google module is normally scanned; load with it as an
    # explicit extra to prove extra_modules entries are registered too.
    load_registry(extra_modules=["omnigent.policies.builtins.google"])
    assert is_registered_handler("omnigent.policies.builtins.google.gdrive_policy") is True
    # Re-scan without extras leaves built-ins intact (idempotent reload).
    load_registry()
    assert is_registered_handler("omnigent.policies.builtins.safety.ask_on_os_tools") is True


def test_automation_defaults_are_buildable_policies_under_distinct_names() -> None:
    """Every default a client pre-selects for a new automation can be saved and built."""
    load_registry()
    defaults = {
        entry.handler: entry.automation_default
        for entry in get_registry()
        if entry.automation_default is not None
    }

    assert sorted(str(default["name"]) for default in defaults.values()) == [
        "no_gcalendar",
        "no_gdrive",
        "no_gmail",
        "session_containment",
        "slack_watched_channels",
    ]
    for handler, default in defaults.items():
        factory_params = default.get("factory_params")
        assert factory_params is None or isinstance(factory_params, dict)
        assert validate_factory_params(handler, factory_params) is None
        spec = FunctionPolicySpec(
            name=str(default["name"]),
            on=None,
            function=FunctionRef(path=handler, arguments=factory_params),
        )
        assert callable(resolve_function_policy(spec).evaluate)


@pytest.mark.parametrize(
    "declared",
    ["no_gmail", {"factory_params": {}}, {"name": ""}, {"name": "x", "factory_params": [1]}],
)
def test_a_malformed_automation_default_is_dropped(
    declared: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment module's bad declaration leaves its policy registered, not a default."""
    module = types.ModuleType("deployment_policies")
    module.POLICY_REGISTRY = [  # type: ignore[attr-defined]
        {"handler": "deployment_policies.guard", "automation_default": declared},
        {"handler": "deployment_policies.other", "automation_default": {"name": "other"}},
    ]
    monkeypatch.setitem(sys.modules, "deployment_policies", module)

    load_registry(extra_modules=["deployment_policies"])
    try:
        guard = get_entry("deployment_policies.guard")
        other = get_entry("deployment_policies.other")
        assert guard is not None and guard.automation_default is None
        assert other is not None and other.automation_default == {"name": "other"}
    finally:
        load_registry()
