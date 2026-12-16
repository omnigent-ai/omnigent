"""The declarative builtin ACP CLI harness catalog (omnigent/acp_cli_harnesses.py).

Two halves:

- Mechanism tests drive a fake catalog row through the shared spawn-env builder
  and the runner dispatch, so the machinery stays covered even while the
  catalog is small.
- Per-row tests parametrize over the real catalog and assert every derived
  registration a row relies on, so adding a row is one dict entry and this
  module proves the wiring end to end.
"""

from __future__ import annotations

import dataclasses
import json
import shlex
from pathlib import Path

import pytest

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES, AcpCliHarness
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_install_spec import HarnessInstallSpec
from omnigent.harness_plugins import (
    harness_capabilities,
    harness_install_keys,
    harness_labels,
    harness_modules,
    install_specs,
    valid_harnesses,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.onboarding.harness_install import ui_setup_steps
from omnigent.runtime.workflow import _build_acp_cli_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec

_FAKE_ROW = AcpCliHarness(
    install=HarnessInstallSpec(
        "Fake CLI",
        "fakecli",
        None,
        login_args=("login", "--device"),
        install_hint="curl -fsSL https://fake.example/install.sh | bash",
    ),
    args=("agent", "stdio"),
    aliases=("fake-cli",),
)


def _spec(
    harness: str,
    os_env: OSEnvSpec | None = None,
    *,
    permission_mode: str | None = None,
    model: str | None = None,
) -> AgentSpec:
    config: dict[str, object] = {"harness": harness}
    if permission_mode is not None:
        config["permission_mode"] = permission_mode
    return AgentSpec(
        spec_version=1,
        name=f"test-{harness}",
        instructions="Test agent.",
        executor=ExecutorSpec(type="omnigent", config=config, model=model),
        os_env=os_env,
    )


# ---------------------------------------------------------------------------
# Mechanism (fake row)
# ---------------------------------------------------------------------------


def test_spawn_env_forwards_cwd_sandbox_and_quotes_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared builder forwards session cwd + os_env and shell-quotes argv0.

    These are exactly the fields a hand-rolled thin wrap historically dropped
    (a spec sandbox silently ignored, the session folder falling back to the
    runner workspace), so the catalog path must prove them.
    """
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.delenv("OMNIGENT_FAKECLI_PATH", raising=False)
    # A resolved binary path containing a space must survive the round-trip
    # through the shlex-split command string.
    monkeypatch.setattr(
        "omnigent._platform.resolve_cli_binary",
        lambda name, **k: "/opt/fake cli/fakecli" if name == "fakecli" else None,
    )
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="omnibox"),
        fork=False,
    )
    env = _build_acp_cli_spawn_env(
        _spec("fakecli", os_env=os_env), harness="fakecli", cwd=Path("/work/space")
    )

    assert shlex.split(env["HARNESS_ACP_COMMAND"]) == [
        "/opt/fake cli/fakecli",
        "agent",
        "stdio",
    ]
    assert env["HARNESS_ACP_NAME"] == "Fake CLI"
    assert env["HARNESS_ACP_CWD"] == "/work/space"
    # Disabled build support must retain the payload understood by older runners.
    expected_os_env = dataclasses.asdict(os_env)
    expected_os_env["sandbox"].pop("docker_build")
    assert json.loads(env["HARNESS_ACP_OS_ENV"]) == expected_os_env
    # A spec without a model sends no model var.
    assert "HARNESS_ACP_MODEL" not in env


@pytest.mark.parametrize("row_passthrough", [(), ("TEST_ROW_AUTH",)])
def test_jcode_connect_injects_gateway_env_and_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    row_passthrough: tuple[str, ...],
) -> None:
    """On a managed-connect host (and no explicit spec key), the jcode row's spawn env
    carries the broker bearer + JCODE_HOME + runtime dir and names ALL THREE in
    HARNESS_ACP_ENV_PASSTHROUGH — mandatory, since the ACP wrap forwards only
    passthrough-named vars to the jcode subprocess."""
    monkeypatch.setattr(
        "omnigent.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: False
    )
    monkeypatch.setattr(
        "omnigent.host.jcode_databricks.connect_jcode_gateway_env",
        lambda **_kw: {
            "JCODE_DBX_TOKEN": "fresh-bearer",
            "JCODE_HOME": "/tmp/jc-home",
            "JCODE_RUNTIME_DIR": "/tmp/jc-home/run",
        },
    )
    monkeypatch.setitem(
        ACP_CLI_HARNESSES,
        "jcode",
        dataclasses.replace(ACP_CLI_HARNESSES["jcode"], env_passthrough=row_passthrough),
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert env["JCODE_DBX_TOKEN"] == "fresh-bearer"
    assert env["JCODE_HOME"] == "/tmp/jc-home"
    assert env["JCODE_RUNTIME_DIR"] == "/tmp/jc-home/run"
    names = set(env["HARNESS_ACP_ENV_PASSTHROUGH"].split(","))
    assert {"JCODE_DBX_TOKEN", "JCODE_HOME", "JCODE_RUNTIME_DIR", *row_passthrough} <= names
    assert ("TEST_ROW_AUTH" in names) == bool(row_passthrough)


def test_jcode_no_connect_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off a managed-connect host (connect_jcode_gateway_env returns None), the jcode row's
    spawn env carries no JCODE_* vars and no passthrough — laptop/non-connect untouched."""
    monkeypatch.setattr(
        "omnigent.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: False
    )
    monkeypatch.setattr(
        "omnigent.host.jcode_databricks.connect_jcode_gateway_env",
        lambda **_kw: None,
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert "JCODE_DBX_TOKEN" not in env
    assert "JCODE_HOME" not in env
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_jcode_explicit_api_key_skips_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A jcode agent with its own API key must NOT be rerouted through the owner's
    gateway: when api_key_auth_precludes_broker(spec) is True, the connect helper is
    never consulted and no JCODE_* vars are injected."""
    called = False

    def _should_not_run(**_kw):
        nonlocal called
        called = True
        return {"JCODE_DBX_TOKEN": "x", "JCODE_HOME": "/y", "JCODE_RUNTIME_DIR": "/y/run"}

    monkeypatch.setattr(
        "omnigent.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: True
    )
    monkeypatch.setattr(
        "omnigent.host.jcode_databricks.connect_jcode_gateway_env", _should_not_run
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert called is False
    assert "JCODE_DBX_TOKEN" not in env
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_spawn_env_honors_path_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.setenv("OMNIGENT_FAKECLI_PATH", "/custom/fakecli")
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert shlex.split(env["HARNESS_ACP_COMMAND"])[0] == "/custom/fakecli"
    # No session cwd and no os_env on the spec: neither var may be emitted, so
    # the wrap falls back to OMNIGENT_RUNNER_WORKSPACE / its own default.
    assert "HARNESS_ACP_CWD" not in env
    assert "HARNESS_ACP_OS_ENV" not in env


def test_runner_dispatch_routes_catalog_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """_build_spawn_env_from_spec picks up any catalog row without new wiring."""
    from omnigent.runner.app import _build_spawn_env_from_spec

    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.delenv("OMNIGENT_FAKECLI_PATH", raising=False)
    env = _build_spawn_env_from_spec(_spec("fakecli"), "fakecli")
    assert env is not None
    assert env["HARNESS_ACP_NAME"] == "Fake CLI"
    assert shlex.split(env["HARNESS_ACP_COMMAND"])[-2:] == ["agent", "stdio"]


def test_fake_row_login_command() -> None:
    assert _FAKE_ROW.login_command == "fakecli login --device"
    assert _FAKE_ROW.label == "Fake CLI"
    assert _FAKE_ROW.binary == "fakecli"


def test_spawn_env_mirrors_row_omnigent_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows that opt out of MCP injection must propagate that to the wrap.

    A vendor CLI that rejects ``session/new`` mcpServers (jcode) fails every
    session if the Omnigent MCP server is advertised, so the row flag has to
    reach ``HARNESS_ACP_OMNIGENT_MCP`` rather than relying on the wrap's
    default-on.
    """
    no_mcp_row = dataclasses.replace(_FAKE_ROW, omnigent_mcp=False)
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", no_mcp_row)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_OMNIGENT_MCP"] == "0"

    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_OMNIGENT_MCP"] == "1"


def test_spawn_env_names_a_row_auth_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row's own auth variable must be named for the deny-by-default spawn env.

    The wrap forwards only passthrough-named vars, so a vendor CLI that
    authenticates from its own key starts unauthenticated when the row's
    variable is left out, even though the setup hint told the user to set it.
    """
    keyed_row = dataclasses.replace(_FAKE_ROW, env_passthrough=("FAKE_API_KEY",))
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", keyed_row)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_ENV_PASSTHROUGH"] == "FAKE_API_KEY"

    # A row declaring none leaves the var unset rather than naming an empty
    # list, so the wrap keeps its own default.
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_grok_row_passes_through_its_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real Grok row must forward the key its auth hint advertises.

    ``XAI_API_KEY`` is the documented API-key path for Grok Build, and an
    API-key-only user has no OAuth login to fall back on.
    """
    row = ACP_CLI_HARNESSES["grok"]
    assert "XAI_API_KEY" in row.install.auth_hint
    env = _build_acp_cli_spawn_env(_spec("grok"), harness="grok")
    assert "XAI_API_KEY" in env["HARNESS_ACP_ENV_PASSTHROUGH"].split(",")

    from omnigent.inner.acp_executor import AcpExecutor
    from omnigent.inner.acp_harness import _build_acp_executor

    for name in ("OMNIGENT_RUNNER_ENV_PASSTHROUGH", "HARNESS_ACP_OS_ENV", "HARNESS_ACP_ENV_UNSET"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("XAI_API_KEY", "example-xai-value")
    monkeypatch.setenv("UNRELATED_API_KEY", "example-unrelated-value")
    executor = _build_acp_executor()
    assert isinstance(executor, AcpExecutor)
    child_env = executor._build_spawn_env()
    assert child_env.get("XAI_API_KEY") == "example-xai-value"
    assert "UNRELATED_API_KEY" not in child_env


# ---------------------------------------------------------------------------
# Per-row registration (parametrized over the real catalog)
# ---------------------------------------------------------------------------


# Rows whose vendor behavior earns their own thin wrap, which injects an
# AcpExtension into the same shared ACP executor. Listing one here is deliberate:
# it declares that the row no longer runs the shared wrap and may declare
# capabilities the generic profile does not. Empty since Devin's ACP row was
# replaced by the native wrap; the check stays for the next vendor row.
_VENDOR_WRAPS: dict[str, str] = {}


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_catalog_row_is_fully_registered(name: str) -> None:
    """One catalog row must yield every registration a harness needs."""
    row = ACP_CLI_HARNESSES[name]

    assert name in valid_harnesses()
    assert harness_labels()[name] == row.label
    assert harness_modules()[name] == _VENDOR_WRAPS.get(name, "omnigent.inner.acp_harness")

    caps = harness_capabilities()
    if name in _VENDOR_WRAPS:
        # A vendor wrap injects an AcpExtension, so the row may declare more than
        # the generic profile — but only on the axes that extension implements.
        # Normalizing those back must reproduce "acp" exactly, so a vendor cannot
        # quietly diverge on resume, auth, effort, or anything else.
        assert caps[name].subagents is True, name
        assert dataclasses.replace(caps[name], subagents=caps["acp"].subagents) == caps["acp"]
    else:
        # Same declared profile as the generic "acp" harness they run through.
        assert caps[name] == caps["acp"]
    assert install_specs()[name] == row.install
    for spelling in (name, *row.aliases):
        assert harness_install_keys()[spelling] == name
    for alias in row.aliases:
        assert canonicalize_harness(alias) == name
    # The setup checklist must exist, and rows with a vendor login must show it.
    steps = ui_setup_steps(name)
    assert steps
    if row.login_command is not None and row.install.package is not None:
        assert any(step.command == row.login_command for step in steps)
    # `omni setup` renders a row per catalog entry and needs somewhere to point a
    # user who hasn't installed the CLI. Without one the row would say "Not
    # installed" with no way to fix it.
    assert row.install.install_hint or row.install.package


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_catalog_row_spawn_env_builds(name: str) -> None:
    """The shared builder produces a launchable command for every real row."""
    row = ACP_CLI_HARNESSES[name]
    env = _build_acp_cli_spawn_env(_spec(name), harness=name)
    argv = shlex.split(env["HARNESS_ACP_COMMAND"])
    assert argv[0], "argv[0] must resolve to a non-empty binary"
    if row.args:
        assert argv[-len(row.args) :] == list(row.args)
    assert env["HARNESS_ACP_NAME"] == row.label
    assert env["HARNESS_ACP_OMNIGENT_MCP"] == ("1" if row.omnigent_mcp else "0")


# ---------------------------------------------------------------------------
# `omni setup` drill-in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_setup_drill_in_names_install_and_login(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Selecting a builtin ACP row in ``omni setup`` names how to install and sign in.

    These rows own their auth and install out-of-band, so the drill-in is the only
    place a user learns the two commands. Without it the row is a dead end — which
    is what shipped before: ``grok`` was addressable via ``--harness grok`` but
    absent from setup entirely, making a builtin *less* discoverable than a
    user-configured ``acp:`` entry.

    **What breaks if this fails**: a user picks the harness in setup and is told
    nothing about how to make it work.
    """
    from omnigent import cli_config

    row = ACP_CLI_HARNESSES[name]
    # Force the "not installed" branch so the install hint has to be shown.
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _binary: None)
    cli_config._show_acp_cli_harness(name)

    out = capsys.readouterr().out
    assert row.label in out
    assert (row.install.install_hint or row.binary) in out
    if row.login_command:
        assert row.login_command in out
    # Tells the user how to actually launch it.
    assert f"--harness {name}" in out


def test_setup_drill_in_ignores_unknown_row() -> None:
    """A stale key (concurrent config change) must not raise."""
    from omnigent import cli_config

    cli_config._show_acp_cli_harness("definitely-not-a-row")


def test_spawn_env_forwards_permission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A builtin row honors ``permission_mode`` too, not just configured agents.

    Devin and Grok Build are builtin rows, so they take this builder rather than
    ``_build_acp_spawn_env``. Missing it here would leave the option working for
    a self-registered ``acp:devin`` but silently inert for the builtin ``devin-acp``
    the picker offers.
    """
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.setattr(
        "omnigent._platform.resolve_cli_binary", lambda _b, **k: "/usr/bin/fakecli"
    )

    env = _build_acp_cli_spawn_env(
        _spec("fakecli", permission_mode="bypassPermissions"), harness="fakecli"
    )
    assert env["HARNESS_ACP_PERMISSION_MODE"] == "bypassPermissions"
    # Absent -> unset, so the wrap keeps its prompting default.
    assert "HARNESS_ACP_PERMISSION_MODE" not in _build_acp_cli_spawn_env(
        _spec("fakecli"), harness="fakecli"
    )


def test_spawn_env_forwards_model_only_for_rows_that_select_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose CLI switches models over ACP gets the spec's model; others don't."""
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.setitem(
        ACP_CLI_HARNESSES, "modelcli", dataclasses.replace(_FAKE_ROW, forwards_model=True)
    )
    monkeypatch.setattr(
        "omnigent._platform.resolve_cli_binary", lambda _b, **k: "/usr/bin/fakecli"
    )

    selecting = _build_acp_cli_spawn_env(_spec("modelcli", model="m-1"), harness="modelcli")
    assert selecting["HARNESS_ACP_MODEL"] == "m-1"
    fixed = _build_acp_cli_spawn_env(_spec("fakecli", model="m-1"), harness="fakecli")
    assert "HARNESS_ACP_MODEL" not in fixed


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


# ---------------------------------------------------------------------------
# jcode managed-connect support
# ---------------------------------------------------------------------------
