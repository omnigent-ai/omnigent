"""Only a person's input can run a codex-native "!command" directly (SEC-38889).

A saved startup input records whether a person sent it, so a session an agent,
runner or automation creates with a "!command" cannot run it as shell later.
The caller that knows the input's origin says so; nothing is inferred from the
absence of relay headers.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.datastructures import Headers

from omnigent.entities.conversation import StartupInputOptions
from omnigent.harnesses.codex_native.shell_input import shell_command_from_input
from omnigent.inner import codex_native_executor
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_MARKER_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    runner_tunnel_headers,
)
from omnigent.server import startup_inputs
from omnigent.server.routes.sessions import routes_core, routes_events
from omnigent.server.scheduled import fire
from omnigent.server.schemas import SessionEventInput

_WORKFLOW_RUN_ID = "0123456789abcdef0123456789abcdef"


def _message(role: str = "user", **fields: Any) -> SessionEventInput:
    return SessionEventInput(
        type="message",
        data={"role": role, "content": [{"type": "input_text", "text": "!id"}]},
        **fields,
    )


def _request(headers: dict[str, str]) -> Any:
    return SimpleNamespace(headers=Headers(headers))


def test_vouched_input_is_saved_as_human() -> None:
    assert startup_inputs._saved_human_input(True) is True


def test_unvouched_input_is_not_human() -> None:
    assert startup_inputs._saved_human_input(False) is False


def test_scheduled_run_in_scope_is_never_human(monkeypatch) -> None:
    monkeypatch.setattr(startup_inputs, "current_scheduled_run", lambda: object())
    assert startup_inputs._saved_human_input(True) is False


def test_person_initial_input_is_human() -> None:
    request = _request({"x-forwarded-email": "owner@example.com"})
    assert routes_core._is_person_initial_input(request, _message()) is True


def test_relayed_initial_input_is_not_human() -> None:
    for header in (
        RUNNER_TUNNEL_TOKEN_HEADER,
        RUNNER_TUNNEL_MARKER_HEADER,
        ORCHESTRATION_SOURCE_HEADER,
    ):
        assert routes_core._is_person_initial_input(_request({header: "x"}), _message()) is False


def test_runner_sends_the_tunnel_marker_with_or_without_a_binding_token() -> None:
    assert runner_tunnel_headers(None) == {RUNNER_TUNNEL_MARKER_HEADER: "1"}
    assert runner_tunnel_headers("token") == {
        RUNNER_TUNNEL_MARKER_HEADER: "1",
        RUNNER_TUNNEL_TOKEN_HEADER: "token",
    }


def test_workflow_and_non_user_initial_inputs_are_not_human() -> None:
    request = _request({})
    assert (
        routes_core._is_person_initial_input(request, _message(workflow_run_id=_WORKFLOW_RUN_ID))
        is False
    )
    assert routes_core._is_person_initial_input(request, _message(role="assistant")) is False


def test_scheduled_fire_saves_its_prompt_as_not_human() -> None:
    calls: list[dict[str, Any]] = []

    class _RecordingStartupInputs:
        async def enqueue(self, session_id: str, event: SessionEventInput, **kwargs: Any) -> None:
            calls.append(kwargs)

    # Stand-ins carry only what the managed-sandbox dispatch reads.
    deps = cast(Any, SimpleNamespace(startup_inputs=_RecordingStartupInputs()))
    conv = cast(Any, SimpleNamespace(id="session-1"))
    task = cast(
        Any, SimpleNamespace(prompt="!id", source_session_id=None, user_id="owner@example.com")
    )
    dispatch = fire._make_managed_sandbox_dispatch(deps)

    async def _fire() -> None:
        await dispatch(conv, task)

    asyncio.run(_fire())
    assert len(calls) == 1
    assert calls[0].get("human_input", False) is False


def test_inputs_saved_before_the_marker_keep_the_owner_only_check() -> None:
    # An input saved before the field existed was accepted under the owner-only check.
    legacy = StartupInputOptions.model_validate({"model_override": None})
    assert legacy.human_input is None
    assert startup_inputs._delivered_human_input(legacy) is True
    assert startup_inputs._delivered_human_input(StartupInputOptions(human_input=True)) is True
    assert startup_inputs._delivered_human_input(StartupInputOptions(human_input=False)) is False
    assert startup_inputs._delivered_human_input(None) is False


def test_context_defaults_to_not_human() -> None:
    context = startup_inputs.StartupInputContext(None, Headers({}), "owner@example.com", "id1")
    assert context.human_input is False


_HISTORY = [
    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "!id"}]}
]


@pytest.mark.parametrize(
    ("content", "latest"),
    [
        ("!id", lambda labelled: labelled),
        ([{"type": "input_text", "text": "  !id"}], lambda labelled: labelled),
        (_HISTORY, lambda labelled: labelled[-1]["content"]),
    ],
    ids=["string", "text-block", "history"],
)
def test_non_human_shell_input_is_labelled_as_model_input(content: object, latest: Any) -> None:
    assert shell_command_from_input(content) == "id"
    labelled = routes_events._non_human_shell_input_as_model_input(content)
    assert shell_command_from_input(labelled) is None
    # The codex executor classifies the latest user content with its own import.
    assert codex_native_executor._shell_command_from_content(latest(labelled)) is None
    assert "!id" in str(labelled)


def _http_request(headers: dict[str, str]) -> Any:
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return routes_events.Request({"type": "http", "headers": raw})


@pytest.mark.parametrize(
    ("headers", "fields", "expected"),
    [
        ({RUNNER_TUNNEL_TOKEN_HEADER: "x"}, {}, "runner_tunnel_header"),
        ({RUNNER_TUNNEL_MARKER_HEADER: "1"}, {}, "runner_tunnel_marker"),
        (
            {ORCHESTRATION_SOURCE_HEADER: "x", RUNNER_TUNNEL_TOKEN_HEADER: "x"},
            {},
            "orchestration_source_header",
        ),
        ({}, {"workflow_run_id": _WORKFLOW_RUN_ID}, "workflow_run"),
        ({}, {}, "non_user_role"),
    ],
    ids=["runner", "marker", "orchestration", "workflow", "role"],
)
def test_withheld_authorization_names_its_origin_signal(
    headers: dict[str, str], fields: dict[str, Any], expected: str
) -> None:
    reason = routes_events._shell_authorization_withheld_by(
        _http_request(headers), _message(**fields), False
    )
    assert reason == expected


def test_person_and_saved_inputs_name_their_origin_signal() -> None:
    assert (
        routes_events._shell_authorization_withheld_by(_http_request({}), _message(), True) is None
    )
    saved = startup_inputs.StartupInputContext(None, Headers({}), "owner@example.com", "id1")
    assert (
        routes_events._shell_authorization_withheld_by(saved, _message(), False)
        == "saved_input_not_from_person"
    )
    person = startup_inputs.StartupInputContext(
        None, Headers({}), "owner@example.com", "id1", human_input=True
    )
    assert routes_events._shell_authorization_withheld_by(person, _message(), False) is None


@pytest.mark.parametrize(
    ("value", "enabled"), [(None, True), ("1", True), ("0", False), (" 0 ", False)]
)
def test_human_origin_gate_switch(
    monkeypatch: pytest.MonkeyPatch, value: str | None, enabled: bool
) -> None:
    if value is None:
        monkeypatch.delenv("OMNIGENT_CODEX_SHELL_HUMAN_ORIGIN_ENABLED", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_CODEX_SHELL_HUMAN_ORIGIN_ENABLED", value)
    assert routes_events._codex_shell_human_origin_enabled() is enabled
