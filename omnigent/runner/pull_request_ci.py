"""A head commit's CI state from GitHub's REST answers, as GraphQL's ``statusCheckRollup``.

The list shows CI as ``passing``, ``pending`` or ``failing``. GraphQL rolls a commit's check
runs and statuses up into one state; this rolls up the REST answers for the same commit the
same way, so a revalidation that read only REST can answer in the same terms:

- only the latest check run per name and app counts, by ``started_at`` and then ``id``, and
  only the latest status per context;
- any failing item fails the head, else any pending item, or a required check that hasn't
  reported, keeps it pending, else any passing item passes it; with no items there is none.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

CiState = Literal["passing", "pending", "failing"]

# The required status checks one pull request may name, and a check name's length.
MAX_REQUIRED_CHECKS = 50
MAX_CHECK_NAME_CHARACTERS = 255
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# The first state any item has decides the head.
_PRECEDENCE: tuple[CiState, ...] = ("failing", "pending", "passing")
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_FAILING_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)
_STATUS_STATES: Mapping[str, CiState] = {
    "success": "passing",
    "pending": "pending",
    "failure": "failing",
    "error": "failing",
}
# GraphQL's ``StatusState``, as the list stats map it.
GRAPHQL_STATES: Mapping[str, CiState] = {
    "SUCCESS": "passing",
    "FAILURE": "failing",
    "ERROR": "failing",
    "PENDING": "pending",
    "EXPECTED": "pending",
}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _check_run_state(run: Mapping[str, Any]) -> CiState:
    if _text(run.get("status")) != "completed":
        return "pending"
    conclusion = _text(run.get("conclusion"))
    if conclusion in _PASSING_CONCLUSIONS:
        return "passing"
    if conclusion in _FAILING_CONCLUSIONS:
        return "failing"
    # ``stale``, or a completed run GitHub gave no conclusion yet.
    return "pending"


def _status_state(status: Mapping[str, Any]) -> CiState:
    return _STATUS_STATES.get(_text(status.get("state")), "pending")


def _latest(items: Iterable[Mapping[str, Any]], key: Any, order: Any) -> list[Mapping[str, Any]]:
    latest: dict[Any, Mapping[str, Any]] = {}
    for item in items:
        name = key(item)
        if name not in latest or order(item) > order(latest[name]):
            latest[name] = item
    return list(latest.values())


def _app(run: Mapping[str, Any]) -> int:
    app = run.get("app")
    return _number(app.get("id")) if isinstance(app, Mapping) else 0


def rest_rollup(
    check_runs: Iterable[Mapping[str, Any]],
    statuses: Iterable[Mapping[str, Any]],
    required: Iterable[str] = (),
) -> CiState | None:
    """Roll one head's check runs and commit statuses up into its CI state.

    :param check_runs: Every check run of the head, from ``commits/<sha>/check-runs``.
    :param statuses: The head's statuses, from ``commits/<sha>/status``.
    :param required: The names of the base branch's required checks; one no run or status
        has reported keeps the head pending.
    """
    runs = _latest(
        check_runs,
        lambda run: (_text(run.get("name")), _app(run)),
        lambda run: (_text(run.get("started_at")), _number(run.get("id"))),
    )
    contexts = _latest(
        statuses,
        lambda status: _text(status.get("context")),
        lambda status: (
            _text(status.get("updated_at")) or _text(status.get("created_at")),
            _number(status.get("id")),
        ),
    )
    states: list[CiState] = [_check_run_state(run) for run in runs]
    states += [_status_state(status) for status in contexts]
    reported = {_text(run.get("name")) for run in runs} | {
        _text(status.get("context")) for status in contexts
    }
    if any(name not in reported for name in required):
        states.append("pending")
    return next((state for state in _PRECEDENCE if state in states), None)


def ruleset_required_checks(rules: object) -> list[str] | None:
    """The status checks a branch's rulesets require, from ``rules/branches/<branch>``.

    :returns: The check names, or ``None`` when the answer isn't a list of rules.
    """
    if not isinstance(rules, list):
        return None
    names: list[str] = []
    for rule in rules:
        if not isinstance(rule, Mapping) or rule.get("type") != "required_status_checks":
            continue
        parameters = rule.get("parameters")
        checks = (
            parameters.get("required_status_checks") if isinstance(parameters, Mapping) else None
        )
        for check in checks if isinstance(checks, list) else []:
            context = check.get("context") if isinstance(check, Mapping) else None
            if isinstance(context, str) and context not in names:
                names.append(context)
    return names


def valid_check_name(name: str) -> bool:
    """Whether ``name`` can name a required check: 1 to 255 characters, none a control one."""
    return 0 < len(name) <= MAX_CHECK_NAME_CHARACTERS and _CONTROL.search(name) is None
