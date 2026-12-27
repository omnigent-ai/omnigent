"""Built-in CEL expression policy.

A factory that compiles a user-submitted CEL expression into a
policy callable. CEL is non-Turing-complete, side-effect-free,
and guaranteed to terminate — no sandbox escapes, no infinite
loops, no file I/O.

The expression receives the full ``PolicyEvent`` dict as an
``event`` variable and must return a map with a ``result`` key
(``"DENY"``, ``"ASK"``, or ``"ALLOW"``) and an optional
``"reason"`` and/or ``"state_updates"`` key. ``null`` or a map without a
``result`` abstains; any other value (e.g. a bare ``bool``) abstains and logs
a warning, because it is almost always a mistake. Evaluation errors deny the
event and are logged at WARNING.
``state_updates`` must be a list of maps shaped
``{"key": string, "action": "set"|"increment"|"delete"|"append", "value": any}``.
``value`` is required for ``set``, ``increment``, and ``append``, and ignored
for ``delete``.
Keys beginning with ``_policy_`` belong to the runtime and cannot be changed
by CEL expressions.

Register statically in an agent's YAML, or dynamically on a running
session via the policy API.

Static, in an agent ``config.yaml`` (``policies:`` block, parsed by
:mod:`omnigent.inner.loader` — ``handler`` + ``factory_params``)::

    policies:
      block_shell:
        type: function
        handler: omnigent.policies.builtins.cel.cel_policy
        factory_params:
          expression: >-
            event.type == "tool_call" && event.data.name == "sys_os_shell"
            ? {"result": "DENY"} : {"result": "ALLOW"}
          reason: Shell access is blocked.

Static, in a bundled agent spec (``guardrails.policies``, parsed by
:mod:`omnigent.spec.parser` — note the different spelling: a
``function`` mapping with ``path`` + ``arguments``; this parser does
NOT read ``factory_params``)::

    guardrails:
      policies:
        block_shell:
          type: function
          function:
            path: omnigent.policies.builtins.cel.cel_policy
            arguments:
              expression: >-
                event.type == "tool_call" && event.data.name == "sys_os_shell"
                ? {"result": "DENY"} : {"result": "ALLOW"}
              reason: Shell access is blocked.

Dynamic, via the session policy API:

.. code-block:: http

    POST /v1/sessions/{session_id}/policies
    {
        "name": "block_shell",
        "type": "python",
        "handler": "omnigent.policies.builtins.cel.cel_policy",
        "factory_params": {
            "expression": "event.target == 'sys_os_shell' ? {'result': 'DENY'} : null",
            "reason": "Shell access is blocked."
        }
    }

CEL reference: https://cel.dev/overview/cel-overview
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

try:
    import celpy
    import celpy.celtypes
    from celpy import Environment, Runner
    from celpy.adapter import JSON, json_to_cel
    from celpy.celparser import CELParseError
    from celpy.celtypes import DurationType
    from celpy.evaluation import Activation, CELEvalError, Evaluator, Result, base_functions
    from lark import Tree
except ImportError:
    celpy = None  # type: ignore[assignment]

from omnigent.policies.function import _build_event
from omnigent.policies.schema import (
    PolicyCallable,
    PolicyEvent,
    PolicyResponse,
    is_reserved_state_key,
    request_user_text,
)
from omnigent.policies.types import INITIAL_USAGE, EvaluationContext
from omnigent.spec.types import Phase

_log = logging.getLogger(__name__)

# Engines are rebuilt for every evaluation, so compiled programs are reused
# across builds from a bounded cache. A multi-KB expression's AST is up to ~1 MB.
_PROGRAM_CACHE_SIZE = 64
_MAX_VALIDATION_SOURCE_LENGTH = 16_384
_MAX_VALIDATION_STEPS = 50_000
_MAX_VALIDATION_VALUE_WORK = 500_000
_MAX_EVAL_ERROR_SCAN_ITEMS = 50_000
# One uploaded agent bundle may hold many policies across child specs. They share this
# many times the per-policy allowance, so total dry-run work (CPU) stays bounded while a
# realistic bundle of simple policies, which uses a tiny fraction of one allowance, passes.
_BUNDLE_VALIDATION_BUDGET_MULTIPLE = 4
_DURATION_COMPONENT = re.compile(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)([a-z]+)")


class _ValidationLimitExceeded(RuntimeError):
    """Stop the interpreter without becoming a suppressible CEL error value."""


class _ReturnedEvalError(RuntimeError):
    """A consumed response field contains a CEL error."""


@dataclass
class _ValidationBudget:
    """Work shared by all phases and macro evaluations of one creation request."""

    steps: int
    value_work: int

    def step(self) -> None:
        self.steps -= 1
        if self.steps < 0:
            raise _ValidationLimitExceeded

    def check_value(self, value: object) -> None:
        """Charge intermediate values too, including repeated container references."""
        self.value_work -= 1 + (len(value) if isinstance(value, (str, bytes)) else 0)
        if self.value_work < 0:
            raise _ValidationLimitExceeded
        if isinstance(value, Mapping):
            for key, item in value.items():
                self.check_value(key)
                self.check_value(item)
        elif isinstance(value, list):
            for item in value:
                self.check_value(item)


_bundle_budget: contextvars.ContextVar[_ValidationBudget | None] = contextvars.ContextVar(
    "cel_bundle_validation_budget", default=None
)


@contextlib.contextmanager
def bundle_validation_budget() -> Iterator[None]:
    """Make every :func:`validate_cel_policy_params` call in this block share one budget.

    Single-policy callers (session and default policy creation) do not use this and keep
    one fresh per-policy allowance. Inside the block each policy still gets at most the
    per-policy allowance, and what it uses is charged against a bundle-wide allowance of
    ``_BUNDLE_VALIDATION_BUDGET_MULTIPLE`` times that.
    """
    shared = _ValidationBudget(
        _MAX_VALIDATION_STEPS * _BUNDLE_VALIDATION_BUDGET_MULTIPLE,
        _MAX_VALIDATION_VALUE_WORK * _BUNDLE_VALIDATION_BUDGET_MULTIPLE,
    )
    token = _bundle_budget.set(shared)
    try:
        yield
    finally:
        _bundle_budget.reset(token)


def _validation_modulo(left: Result, right: Result) -> Result:
    """Keep Python string formatting from allocating before a budget checkpoint."""
    if isinstance(left, (str, bytes)):
        raise TypeError("CEL remainder requires numbers")
    return base_functions["_%_"](left, right)


def _validation_duration(value: Result) -> DurationType:
    """Parse one component at a time instead of CEL's nested, backtracking regex."""
    if not isinstance(value, str):
        return DurationType(value)
    position = 1 if value.startswith(("+", "-")) else 0
    components: list[float] = []
    while position < len(value):
        match = _DURATION_COMPONENT.match(value, position)
        if match is None or match[2] not in DurationType.scale:
            raise ValueError("Invalid CEL duration")
        components.append(float(match[1]) * DurationType.scale[match[2]])
        position = match.end()
    if not components:
        raise ValueError("Invalid CEL duration")
    seconds = (-1 if value.startswith("-") else 1) * math.fsum(components)
    if not DurationType.MinSeconds <= seconds <= DurationType.MaxSeconds:
        raise ValueError("CEL duration is out of range")
    # Construct from a timedelta so no untrusted string reaches CEL's parser.
    return DurationType(timedelta(seconds=seconds))


def _bounded_cel_error_repr(self: CELEvalError) -> str:
    """Keep nested error diagnostics independent of argument and AST size."""
    return f"{type(self).__name__}(line={self.line}, column={self.column})"


if celpy is not None:
    # cel-python embeds error reprs in new errors, exponentially re-escaping them.
    # Patch the shared type: all()/exists() bypass per-program operator overrides.
    celpy.CELEvalError.__repr__ = _bounded_cel_error_repr

    class _ValidationEvaluator(Evaluator):
        """Creation-only interpreter; cached runners retain their runtime behavior."""

        def __init__(self, ast: Tree, activation: Activation, budget: _ValidationBudget) -> None:
            super().__init__(ast=ast, activation=activation)
            self.budget = budget

        def _visit_tree(self, tree: Tree) -> Result:
            # visit_children() calls _visit_tree() directly, bypassing visit().
            self.budget.step()
            value = super()._visit_tree(tree)
            self.budget.check_value(value)
            return value

        def sub_evaluator(self, ast: Tree) -> _ValidationEvaluator:
            """Share the remaining work with every nested macro invocation."""
            return _ValidationEvaluator(ast, self.activation, self.budget)


def cel_policy(
    *,
    expression: str,
    reason: str = "Denied by policy.",
) -> PolicyCallable:
    """Factory: compile a CEL expression into a policy callable.

    The expression must return a map with a ``result`` key
    (``"DENY"``, ``"ASK"``, or ``"ALLOW"``) and an optional
    ``"reason"`` and/or ``"state_updates"`` key. Returning ``null``
    or a map without a valid ``result`` abstains (ALLOW). Other
    non-decision values (e.g. a bare ``bool``) and unknown ``result``
    values also abstain, and log a warning once per expression. Evaluation
    errors log a warning and return DENY; CEL has no separate error-action
    configuration, so errors never abstain even for expressions that normally
    return ALLOW. ``state_updates`` must be a list of maps shaped
    ``{"key": string, "action": "set"|"increment"|"delete"|"append", "value": any}``.
    ``value`` is required for ``set``, ``increment``, and ``append``,
    and ignored for ``delete``.

    :param expression: CEL expression evaluated per policy event.
        The ``event`` variable is the full
        :class:`~omnigent.policies.schema.PolicyEvent` dict.
        Must return a map, e.g.::

            event.type == "tool_call"
              ? {"result": "ASK", "reason": "Approve?"}
              : {"result": "ALLOW"}

            {"result": "ALLOW",
             "state_updates": [
                 {"key": "call_count", "action": "increment", "value": 1}
             ]}

    :param reason: Fallback reason for DENY/ASK results when
        the map omits a ``"reason"`` key, e.g.
        ``"Shell access is blocked."``.
    :returns: A policy callable following the
        :class:`PolicyCallable` contract.
    :raises ValueError: If the expression has CEL syntax errors.
    """
    if celpy is None:
        raise ImportError(
            "cel-python is required for CEL policies but is not installed. "
            "Install it with: pip install cel-python"
        )

    # Environment() raises the recursion limit deep expressions need; cache
    # hits skip it, so keep that side effect on every build.
    Environment()
    try:
        prog = _compile(expression)
    except CELParseError as exc:
        _log.warning("CEL compile error: %s", exc)
        raise ValueError(f"CEL policy: compile error in expression: {exc}") from exc

    _result_key = celpy.celtypes.StringType("result")
    _reason_key = celpy.celtypes.StringType("reason")
    _state_updates_key = celpy.celtypes.StringType("state_updates")

    def evaluate(event: PolicyEvent) -> PolicyResponse | None:
        cel_event = _cel_event(event)
        try:
            result = prog.evaluate({"event": _event_to_cel(cel_event)})
        except (CELEvalError, ValueError, TypeError) as exc:
            _log.warning(
                "CEL policy evaluation failed for event type %r (%s); denying",
                event.get("type"),
                type(exc).__name__,
            )
            return {"result": "DENY", "reason": "CEL policy evaluation failed."}

        returned_error = _contains_policy_result_eval_error(
            result,
            (_result_key, _reason_key, _state_updates_key),
            _ValidationBudget(_MAX_EVAL_ERROR_SCAN_ITEMS, _MAX_EVAL_ERROR_SCAN_ITEMS),
            deferred_response_keys=(_state_updates_key,),
        )
        if returned_error:
            _log.warning(
                "CEL policy evaluation returned an error or exceeded the error-scan budget "
                "for event type %r; denying",
                event.get("type"),
            )
            return {"result": "DENY", "reason": "CEL policy evaluation failed."}

        if not isinstance(result, celpy.celtypes.MapType):
            if result is not None and not isinstance(result, celpy.celtypes.NullType):
                _warn_non_decision(expression, f"a {type(result).__name__} instead of a map")
            return None

        if _result_key not in result:
            return None
        verdict = str(result[_result_key]).upper()
        if verdict not in ("DENY", "ASK", "ALLOW"):
            # Name only the type: the value can carry event content.
            result_type = type(result[_result_key]).__name__
            _warn_non_decision(expression, f"a {result_type} result other than DENY, ASK or ALLOW")
            return None

        out: PolicyResponse = {"result": verdict}  # type: ignore[typeddict-item]
        if _reason_key in result:
            out["reason"] = str(result[_reason_key])
        elif verdict != "ALLOW":
            out["reason"] = reason
        if _state_updates_key in result:
            try:
                state_updates = _plain_cel_value(result[_state_updates_key])
            except _ReturnedEvalError:
                _log.warning(
                    "CEL policy evaluation returned an error in state_updates "
                    "for event type %r; denying",
                    event.get("type"),
                )
                return {"result": "DENY", "reason": "CEL policy evaluation failed."}
            if not isinstance(state_updates, list):
                raise TypeError("CEL policy: state_updates must be a list of maps.")
            # Approval checkpoints may only be written by trusted runtime policies.
            for update in state_updates:
                if isinstance(update, dict):
                    key = update.get("key")
                    if isinstance(key, str) and is_reserved_state_key(key):
                        raise ValueError("CEL policy: state_updates cannot change reserved keys.")
            out["state_updates"] = state_updates  # type: ignore[typeddict-item]
        return out

    return evaluate


@functools.lru_cache(maxsize=_PROGRAM_CACHE_SIZE)
def _compile(expression: str) -> Runner:
    """
    Parse and program a CEL expression, memoised per process.

    The interpreted runner is reentrant: each ``evaluate`` call builds its
    own evaluator and activation and only reads the shared AST. Parse
    errors are not cached, so invalid expressions raise on every call.

    :param expression: CEL source text.
    :returns: A runner ready to evaluate.
    :raises CELParseError: If the expression has syntax errors.
    """
    env = Environment()
    return env.program(env.compile(expression))


def _event_to_cel(value: object) -> Result:
    """
    Convert an event to CEL values, isolating values CEL cannot represent.

    An unsupported value becomes a returned ``CELEvalError``, so an expression that
    reads it still fails closed while unrelated fields keep evaluating. Entries
    whose key cannot be converted are omitted.

    :param value: A JSON-like event value, e.g. ``{"type": "response", "data": "Done."}``.
    :returns: The CEL value for *value*.
    """
    assert celpy is not None
    if isinstance(value, Mapping):
        items = {}
        for key, item in value.items():
            cel_key = _event_to_cel(key)
            if not isinstance(cel_key, CELEvalError):
                items[cel_key] = _event_to_cel(item)
        return celpy.celtypes.MapType(items)
    if isinstance(value, (list, tuple)):
        # CEL lists can carry error values despite the declared element type.
        return celpy.celtypes.ListType(
            [cast(celpy.celtypes.Value, _event_to_cel(item)) for item in value]
        )
    try:
        return json_to_cel(cast(JSON, value))
    except (ValueError, TypeError, OverflowError):
        return CELEvalError("unsupported event value")


def _cel_event(event: PolicyEvent) -> dict[str, object]:
    """
    Project a policy event onto the value CEL expressions see as ``event``.

    :param event: The policy event, e.g. ``{"type": "response", "data": "Done."}``.
    :returns: The event without its live ``llm_client``, with REQUEST-phase
        ``data`` reduced to the user's text.
    """
    # llm_client is a live object used by Python policy callables;
    # CEL expressions cannot call methods on it and json_to_cel would
    # raise ValueError trying to convert it.
    cel_event: dict[str, object] = {k: v for k, v in event.items() if k != "llm_client"}
    # Request policies expect the user text, not the input gate's structured map.
    if event.get("type") == "request":
        cel_event["data"] = request_user_text(event.get("data"))
    return cel_event


# Payloads that match no tool, model or text, so a dry run reaches the same
# type-specific field accesses an unrelated real event would.
_DRY_RUN_CONTENT: dict[Phase, object] = {
    Phase.REQUEST: {"user_content": "", "attachments": []},
    Phase.TOOL_CALL: {"name": "", "arguments": {}},
    Phase.TOOL_RESULT: {"result": ""},
    Phase.RESPONSE: "",
    Phase.LLM_REQUEST: {
        "model": "",
        "messages_count": 0,
        "tools_count": 0,
        "system_prompt_preview": "",
        "last_user_message": "",
    },
    Phase.LLM_RESPONSE: {"model": "", "text_preview": "", "tool_calls_count": 0},
}


def _dry_run_event(phase: Phase) -> PolicyEvent:
    """
    Build the event a policy receives in *phase*, with neutral values.

    Uses the runtime's event builder plus the identity and usage fields the
    engine injects, so a dry run sees every field a real event carries.

    :param phase: The enforcement point, e.g. ``Phase.TOOL_CALL``.
    :returns: An event without user content.
    """
    is_tool_phase = phase in (Phase.TOOL_CALL, Phase.TOOL_RESULT)
    tool_call = _DRY_RUN_CONTENT[Phase.TOOL_CALL]
    return _build_event(
        EvaluationContext(
            phase=phase,
            content=_DRY_RUN_CONTENT[phase],
            tool_name="" if is_tool_phase else None,
            actor={"run_as": "", "client_id": ""},
            request_data=tool_call if phase is Phase.TOOL_RESULT else None,
            session_state={},
            usage=dict(INITIAL_USAGE),
            model="",
            conversation_id="",
        )
    )


def _contains_eval_error(value: object, budget: _ValidationBudget) -> bool:
    """
    Whether an evaluation result holds an error that CEL returned instead of raising.

    :param value: A value returned by ``Runner.evaluate``, e.g. the map from
        ``{"result": event.data.name == "x" ? "DENY" : "ALLOW"}`` on a request.
    :param budget: The remaining work for this scan.
    :returns: ``True`` when the value, or a value nested in it, is a ``CELEvalError``.
    """
    budget.step()
    if isinstance(value, CELEvalError):
        return True
    if isinstance(value, Mapping):
        return any(
            _contains_eval_error(key, budget) or _contains_eval_error(item, budget)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_eval_error(item, budget) for item in value)
    return False


def _contains_policy_result_eval_error(
    result: object,
    response_keys: Sequence[object],
    budget: _ValidationBudget,
    *,
    deferred_response_keys: Sequence[object] = (),
) -> bool:
    """Inspect map keys and response fields not validated during conversion."""
    if isinstance(result, CELEvalError):
        return True
    if not isinstance(result, Mapping):
        return False
    try:
        if any(_contains_eval_error(key, budget) for key in result):
            return True
        return any(
            key in result
            and key not in deferred_response_keys
            and _contains_eval_error(result[key], budget)
            for key in response_keys
        )
    except (_ValidationLimitExceeded, CELEvalError, ValueError, TypeError):
        return True


def validate_cel_policy_params(factory_params: dict[str, object]) -> str | None:
    """
    Explain why CEL policy arguments would not enforce, before they are stored.

    Compiles the expression, then evaluates it on one neutral event per phase
    with a shared interpreter-step and intermediate-value work budget.
    Session policies see every phase, and an expression that fails here would
    abstain or fail closed on such events instead of deciding them.

    :param factory_params: Schema-checked :func:`cel_policy` arguments, e.g.
        ``{"expression": 'event.type == "tool_call" ? {"result": "ASK"} : null'}``.
    :returns: An error naming the failing phase, or ``None`` when the
        expression evaluates on every phase.
    """
    expression = cast(str, factory_params["expression"])
    if len(expression) > _MAX_VALIDATION_SOURCE_LENGTH:
        return f"CEL policy: expression exceeds {_MAX_VALIDATION_SOURCE_LENGTH} characters."
    shared = _bundle_budget.get()
    if shared is None:
        budget = _ValidationBudget(_MAX_VALIDATION_STEPS, _MAX_VALIDATION_VALUE_WORK)
    else:
        if shared.steps <= 0 or shared.value_work <= 0:
            return _BUNDLE_BUDGET_EXHAUSTED
        budget = _ValidationBudget(
            min(_MAX_VALIDATION_STEPS, shared.steps),
            min(_MAX_VALIDATION_VALUE_WORK, shared.value_work),
        )
    start_steps, start_work = budget.steps, budget.value_work
    # Running out of a budget smaller than the per-policy allowance is the bundle's doing.
    bundle_limited = start_steps < _MAX_VALIDATION_STEPS or start_work < _MAX_VALIDATION_VALUE_WORK
    try:
        return _dry_run(expression, budget, bundle_limited)
    finally:
        if shared is not None:
            shared.steps -= start_steps - max(budget.steps, 0)
            shared.value_work -= start_work - max(budget.value_work, 0)


_BUNDLE_BUDGET_EXHAUSTED = (
    "CEL policy: the bundle's total CEL validation budget was exceeded. "
    "Simplify its CEL expressions or reduce how many it declares."
)


def _dry_run(expression: str, budget: _ValidationBudget, bundle_limited: bool) -> str | None:
    """Compile *expression* and evaluate it on one neutral event per phase within *budget*."""
    # Environment() raises the recursion limit deep expressions need.
    Environment()
    try:
        program = _compile(expression)
    except CELParseError as exc:
        return f"CEL policy: compile error in expression: {exc}"
    for phase in _DRY_RUN_CONTENT:
        activation = {"event": json_to_cel(_cel_event(_dry_run_event(phase)))}
        try:
            base_activation = program.new_activation()
            # Keep the duration type name separate from its validation-only constructor.
            base_activation.identifiers.load_annotations({"duration": DurationType})
            base_activation.functions = base_activation.functions.new_child(
                {"_%_": _validation_modulo, "duration": _validation_duration}
            )
            evaluator = _ValidationEvaluator(program.ast, base_activation, budget)
            failed = _contains_eval_error(evaluator.evaluate(activation), budget)
        except _ValidationLimitExceeded:
            if bundle_limited:
                return _BUNDLE_BUDGET_EXHAUSTED
            return (
                f"CEL policy: expression exceeds the validation work limit on a {phase.value} "
                "event. Simplify the expression or reduce nested collection operations."
            )
        except RecursionError:
            return (
                f"CEL policy: expression is nested too deeply to evaluate a {phase.value} event."
            )
        # cel-python raises some failures as plain Python errors, e.g. OverflowError from int().
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            return (
                f"CEL policy: expression fails to evaluate a {phase.value} event, so those "
                "events would not get its decision. Guard fields that some events lack, e.g. "
                'event.type == "tool_call" && event.data.name == "sys_os_shell", '
                "or has(event.session_state.count)."
            )
    return None


@functools.lru_cache(maxsize=_PROGRAM_CACHE_SIZE)
def _warn_non_decision(expression: str, description: str) -> None:
    """
    Warn that an expression returned a value that is not a decision.

    Memoised so each distinct problem logs once per process rather than on
    every event, since policy engines are rebuilt for every evaluation.

    :param expression: CEL source text, truncated in the log message.
    :param description: What the expression returned, e.g.
        ``"a BoolType instead of a map"``.
    """
    _log.warning(
        "CEL policy expression returned %s, so the policy abstained. "
        'Return a map such as {"result": "DENY"}. Expression: %.200s',
        description,
        expression,
    )


def _plain_cel_value(value: object) -> object:
    """
    Convert CEL wrapper values back to JSON-like Python values.

    :param value: A value returned from ``celpy`` evaluation.
    :returns: A plain ``dict``/``list``/scalar value suitable for
        :class:`FunctionPolicy` response coercion.
    :raises _ReturnedEvalError: If a returned CEL error is being consumed.
    """
    if isinstance(value, CELEvalError):
        raise _ReturnedEvalError
    if celpy is not None:
        if isinstance(value, celpy.celtypes.BoolType):
            return bool(value)
        if isinstance(value, celpy.celtypes.NullType):
            return None
        if isinstance(value, celpy.celtypes.StringType):
            return str(value)
        if isinstance(value, celpy.celtypes.BytesType):
            return bytes(value)
        if isinstance(value, (celpy.celtypes.IntType, celpy.celtypes.UintType)):
            return int(value)
        if isinstance(value, celpy.celtypes.DoubleType):
            return float(value)
    if isinstance(value, Mapping):
        return {str(_plain_cel_value(k)): _plain_cel_value(v) for k, v in value.items()}
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, Sequence):
        return [_plain_cel_value(item) for item in value]
    return value


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = (
    []
    if celpy is None
    else [
        {
            "handler": "omnigent.policies.builtins.cel.cel_policy",
            "kind": "factory",
            "name": "CEL Expression Policy",
            "description": (
                "Evaluate a CEL (Common Expression Language) expression against "
                "every policy event. The expression receives the full event as "
                '`event` and must return a map with `result` ("DENY", "ASK", or '
                '"ALLOW") plus optional `reason` and/or `state_updates` keys. '
                "`state_updates` must be a list of maps with `key`, `action`, "
                'and `value`; valid actions are "set", "increment", "delete", '
                'and "append". `value` is ignored for "delete". '
                "CEL is non-Turing-complete and side-effect-free."
            ),
            "params_schema": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": (
                            "CEL expression. The `event` variable holds the PolicyEvent dict. "
                            "Must return a map: "
                            '{"result": "DENY"|"ASK"|"ALLOW", "reason": "...", '
                            '"state_updates": [...]}. '
                            "`state_updates` must be a list of maps shaped "
                            '{"key": string, "action": '
                            '"set"|"increment"|"delete"|"append", "value": any}; '
                            "`value` is required for set/increment/append and ignored "
                            "for delete. "
                            "Keys beginning with `_policy_` are reserved for the runtime. "
                            "Attempting to update one denies the event and discards this "
                            "CEL result's entire state-update list. "
                            "Event fields: "
                            'event.type ("request"|"tool_call"|"tool_result"|'
                            '"response"|"llm_request"|"llm_response"|"output_logged"); '
                            "event.target (tool name on tool_call/tool_result, null otherwise); "
                            "event.data (phase-specific: string for request/response, "
                            '{"name": str, "arguments": map} for tool_call, '
                            '{"result": any} for tool_result, '
                            '{"model": str, "messages_count": int, "tools_count": int,'
                            ' "system_prompt_preview": str, "last_user_message": str}'
                            " for llm_request); "
                            "event.context.actor.run_as (user email); "
                            "event.context.usage.total_cost_usd (session spend). "
                            "The expression runs on every event type, so guard "
                            "type-specific fields with event.type; an expression that "
                            "fails to evaluate on any event type is rejected. "
                            "Creation also limits source length to 16,384 characters "
                            "and bounds validation work; simplify expensive expressions. "
                            "Example: "
                            'event.type == "tool_call" && event.data.name == "sys_os_shell" '
                            '? {"result": "DENY", "reason": "Shell blocked."} '
                            ': {"result": "ALLOW"}'
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Fallback reason for DENY/ASK when the map omits a reason key."
                        ),
                        "default": "Denied by policy.",
                    },
                },
                "required": ["expression"],
            },
            "params_validator": validate_cel_policy_params,
        },
    ]
)
