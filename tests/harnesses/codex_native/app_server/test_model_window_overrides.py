"""Per-session context-window launch args reach the app-server that runs turns."""

import sys
from pathlib import Path

import pytest

from omnigent.harnesses.codex_native import app_server as codex_native_app_server
from omnigent.harnesses.codex_native.app_server import (
    codex_auto_compact_launch_args,
    codex_model_window_overrides,
)


@pytest.mark.parametrize(
    "args",
    [
        ["-c", "model_context_window=872000"],
        ["--config", "model_context_window=872000"],
        ["--config=model_context_window=872000"],
        ["-cmodel_context_window=872000"],
        ["-c", "model_context_window = 872000"],
        ["-c", "model_context_window=872_000"],
    ],
)
def test_carries_context_window_in_every_spelling(args: list[str]) -> None:
    """Every Codex launch-argument spelling carries the window."""
    assert codex_model_window_overrides(args) == ["model_context_window=872000"]


def test_carries_both_window_keys_and_nothing_else() -> None:
    """Only the window keys are carried; other config stays on the TUI."""
    args = [
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        "model_context_window=872000",
        "--model",
        "gpt-5.5",
        "-c",
        "model_auto_compact_token_limit=700000",
        "-c",
        'model="other"',
    ]
    assert codex_model_window_overrides(args) == [
        "model_context_window=872000",
        "model_auto_compact_token_limit=700000",
    ]


@pytest.mark.parametrize(
    ("assignments", "expected"),
    [
        (["400000", "872000"], ["model_context_window=872000"]),
        (["872000", '"wide"'], []),
        (["872000", "0"], []),
        (['"wide"', "872000"], ["model_context_window=872000"]),
    ],
)
def test_last_assignment_of_the_window_wins(assignments: list[str], expected: list[str]) -> None:
    """Codex applies overrides in order, so only the final assignment decides."""
    args = [arg for value in assignments for arg in ("-c", f"model_context_window={value}")]
    assert codex_model_window_overrides(args) == expected


@pytest.mark.parametrize("value", ["-1", "true", "872000.5", '"872000"', "", "[1]"])
def test_ignores_values_that_are_not_positive_integers(value: str) -> None:
    """A malformed window is not forwarded to the app-server."""
    assert codex_model_window_overrides(["-c", f"model_context_window={value}"]) == []


def test_no_window_when_args_are_empty_or_after_the_prompt_separator() -> None:
    """Missing, truncated or prompt-tail args carry nothing."""
    assert codex_model_window_overrides(None) == []
    assert codex_model_window_overrides([]) == []
    assert codex_model_window_overrides(["-c"]) == []
    assert codex_model_window_overrides(["--", "-c", "model_context_window=872000"]) == []


def test_build_carries_launch_window_into_the_app_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch args' window rides the app-server argv beside the pinned model."""
    monkeypatch.setattr(codex_native_app_server, "_find_codex_cli", lambda: sys.executable)
    server = codex_native_app_server.build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model="gpt-5.5",
        profile=None,
        bridge_dir=tmp_path / "bridge",
        ap_server_url=None,
        ap_auth_headers={},
        terminal_launch_args=[
            "-c",
            'model_reasoning_effort="high"',
            "-c",
            "model_context_window=872000",
        ],
    )
    assert server.config_overrides == ["model_context_window=872000", 'model="gpt-5.5"']


@pytest.mark.parametrize(
    ("args", "window", "expected"),
    [
        (["--model", "gpt-6"], None, ["--model", "gpt-6"]),
        (
            ["--model", "gpt-6"],
            250_000,
            ["-c", "model_auto_compact_token_limit=250000", "--model", "gpt-6"],
        ),
        (
            ["-c", "model_auto_compact_token_limit=90000"],
            250_000,
            ["-c", "model_auto_compact_token_limit=90000"],
        ),
    ],
)
def test_auto_compact_limit_is_added_unless_the_args_set_one(
    args: list[str], window: int | None, expected: list[str]
) -> None:
    assert codex_auto_compact_launch_args(args, window) == expected


@pytest.mark.asyncio
async def test_a_legacy_window_label_without_the_identity_binding_sets_no_codex_arg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A legacy snapshot's copied window never reaches Codex, from a snapshot or a fallback."""
    from omnigent.runner.native import orchestration
    from omnigent.stores.conversation_store import (
        AUTO_COMPACT_WINDOW_LABEL_KEY,
        auto_compact_window_from_labels,
    )

    legacy_labels = {AUTO_COMPACT_WINDOW_LABEL_KEY: "120000"}
    args = ["--model", "gpt-6"]
    assert (
        codex_auto_compact_launch_args(args, auto_compact_window_from_labels(legacy_labels))
        == args
    )

    async def legacy_snapshot(**_kwargs: object) -> dict[str, object]:
        return {
            "workspace": str(tmp_path),
            "external_session_id": "ext-legacy",
            "labels": legacy_labels,
            "terminal_launch_args": args,
            "model_override": None,
            "reasoning_effort": None,
            "harness_override": None,
            "cost_control_mode_override": None,
        }

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.example")
    monkeypatch.setattr(orchestration, "_fetch_native_launch_snapshot", legacy_snapshot)
    config = await orchestration._codex_native_launch_config(
        session_id="conv_legacy", server_client=None, session_init=None
    )
    assert config.terminal_launch_args == args


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [True, False])
async def test_a_request_window_reaches_codex_only_for_an_identity_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: bool
) -> None:
    """An older server forwards a window unchecked; only a trusted identity session takes it."""
    import httpx

    from omnigent.runner.native import orchestration
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    labels = {PROJECT_IDENTITY_LABEL_KEY: "role-id"} if identity else {}
    snapshot = {
        "workspace": str(tmp_path),
        "external_session_id": "ext-request",
        "labels": labels,
        "terminal_launch_args": [],
        "model_override": None,
        "reasoning_effort": None,
        "harness_override": None,
        "cost_control_mode_override": None,
    }
    client = httpx.AsyncClient(
        base_url="http://server.example",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=snapshot)),
    )
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.example")
    try:
        config = await orchestration._codex_native_launch_config(
            session_id="conv_request",
            server_client=client,
            session_init=None,
            auto_compact_window=120_000,
        )
    finally:
        await client.aclose()
    assert (
        "model_auto_compact_token_limit=120000" in (config.terminal_launch_args or [])
    ) is identity


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        # An automation run takes the server's window.
        (
            {"omnigent.scheduled_task_origin": "task_1", "omnigent.scheduled_task_run": "run_1"},
            120_000,
        ),
        # A fork of a run keeps only the origin, and a person's continued session only the run.
        ({"omnigent.scheduled_task_origin": "task_1"}, None),
        ({"omnigent.scheduled_task_run": "run_1"}, None),
    ],
    ids=["automation-run", "fork-of-run", "person-continued"],
)
def test_only_an_automation_run_takes_the_servers_window(
    labels: dict[str, str], expected: int | None
) -> None:
    from omnigent.stores.conversation_store import auto_compact_window_for_launch

    window = auto_compact_window_for_launch(labels, requested_window=120_000, requested_off=False)
    assert window == expected
