"""Grok Build's model forwarding and the CLI model listings in omnigent/acp_cli_models.py."""

from __future__ import annotations

import pytest

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.spec.types import AgentSpec, ExecutorSpec


@pytest.fixture(autouse=True)
def _fresh_grok_cache() -> None:
    from omnigent.acp_cli_models import clear_grok_model_cache

    clear_grok_model_cache()


def _spec(harness: str, *, model: str | None = None) -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        name=f"test-{harness}",
        instructions="Test agent.",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}, model=model),
    )


def test_grok_row_forwards_the_session_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grok Build selects models over ACP, so a picker pick must reach it at launch.

    The runner also sends the spec model as the reset target, so clearing a pick
    returns to the spec's model (or Grok's own) instead of keeping the launch pick.
    """
    from omnigent.runner.app import _build_spawn_env_from_spec

    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _b, **k: "/usr/bin/grok")
    env = _build_spawn_env_from_spec(_spec("grok", model="grok-4.5"), "grok")
    assert env is not None
    assert env["HARNESS_ACP_MODEL"] == "grok-4.5"
    assert env["HARNESS_ACP_DEFAULT_MODEL"] == "grok-4.5"


def test_catalog_marks_model_forwarding_rows_for_the_picker() -> None:
    """``model_picker`` tells the web picker which ACP rows take a model pick."""
    from omnigent.harness_plugins import harness_catalog

    rows = {row["id"]: row for row in harness_catalog()}
    assert rows["grok"]["model_picker"] is True
    for name, row in ACP_CLI_HARNESSES.items():
        if name in rows and not row.forwards_model:
            assert "model_picker" not in rows[name], name


# ---------------------------------------------------------------------------
# CLI model listings (omnigent/acp_cli_models.py)
# ---------------------------------------------------------------------------


def test_parse_cli_model_list_reads_grok_listing() -> None:
    from omnigent.acp_cli_models import parse_cli_model_list

    text = (
        "Model 'kimi-k3' is using its own API key.\n\n"
        "Default model: grok-4.6\n\n"
        "Available models:\n"
        "  * grok-4.6 (default)\n"
        "  - grok-4.5\n"
        "  - kimi-k3\n"
        "  - databricks-grok-4-6\n"
    )
    assert parse_cli_model_list(text) == [
        {"id": "grok-4.6", "displayName": "grok-4.6", "isDefault": True},
        {"id": "grok-4.5", "displayName": "grok-4.5", "isDefault": False},
        {"id": "kimi-k3", "displayName": "kimi-k3", "isDefault": False},
        {"id": "databricks-grok-4-6", "displayName": "databricks-grok-4-6", "isDefault": False},
    ]


@pytest.mark.parametrize(
    ("text", "default"),
    [
        # No header: the explicit mark wins over the current-model star.
        ("* a-1\n- b-2 (default)\n", "b-2"),
        # Neither header nor mark: the star names the current model.
        ("- a-1\n* b-2\n", "b-2"),
        ("- a-1\n- b-2\n", None),
    ],
)
def test_parse_cli_model_list_default_fallbacks(text: str, default: str | None) -> None:
    from omnigent.acp_cli_models import parse_cli_model_list

    rows = parse_cli_model_list(text)
    assert [row["id"] for row in rows if row["isDefault"]] == ([default] if default else [])


def test_parse_cli_model_list_keeps_display_names_and_drops_duplicates() -> None:
    from omnigent.acp_cli_models import parse_cli_model_list

    rows = parse_cli_model_list("- m-1  Model One (default)\n- m-1\nError: nothing\n")
    assert rows == [{"id": "m-1", "displayName": "Model One", "isDefault": True}]


def test_grok_model_options_shells_the_resolved_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from omnigent import acp_cli_models

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["timeout"] == 3.0
        return subprocess.CompletedProcess(argv, 0, stdout="  * grok-4.6 (default)\n", stderr="")

    monkeypatch.setenv("OMNIGENT_GROK_PATH", "/custom/grok")
    monkeypatch.setattr(acp_cli_models.subprocess, "run", fake_run)
    assert acp_cli_models.grok_model_options(timeout_s=3.0) == [
        {"id": "grok-4.6", "displayName": "grok-4.6", "isDefault": True}
    ]
    assert calls == [["/custom/grok", "models"]]
    # Picker polling reuses the listing instead of relaunching the CLI.
    assert acp_cli_models.grok_model_options(timeout_s=3.0)[0]["id"] == "grok-4.6"
    assert len(calls) == 1
