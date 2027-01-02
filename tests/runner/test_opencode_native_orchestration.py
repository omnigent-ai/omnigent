"""Tests for opencode-native runner orchestration helpers (launch, fork, TUI args)."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

import omnigent.runner.native.orchestration as orchestration
from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.harnesses.opencode_native.bridge import (
    OpenCodeNativeBridgeState,
    opencode_db_path_for_bridge_dir,
    retire_bridge_state,
    update_opencode_session_id,
    write_bridge_state,
)
from omnigent.runner.native.orchestration import (
    _opencode_model_options_from_catalog,
    _opencode_model_ref,
    _OpenCodeNativeLaunchConfig,
    _prepare_opencode_native_fork,
    _sanitize_opencode_tui_args,
)


class _Resp:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _SnapshotClient:
    """Async client stub returning one session snapshot."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self._snapshot = snapshot

    async def get(
        self, url: str, timeout: float | None = None, params: dict[str, str] | None = None
    ) -> _Resp:
        return _Resp(200, self._snapshot)


async def test_launch_config_reads_fork_source_labels(monkeypatch: Any) -> None:
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    snapshot = {
        "workspace": "/tmp/repo",
        "labels": {
            "omnigent.fork.source_id": "conv_source",
            "omnigent.fork.source_external_session_id": "ses_src",
            "omnigent.fork.carry_history": "1",
        },
    }
    cfg = await orchestration._opencode_native_launch_config(
        session_id="conv_clone",
        server_client=_SnapshotClient(snapshot),  # type: ignore[arg-type]
    )
    assert cfg.fork_source_id == "conv_source"
    assert cfg.fork_source_external_id == "ses_src"
    assert cfg.fork_carry_history is True


async def test_launch_config_without_fork_labels(monkeypatch: Any) -> None:
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    cfg = await orchestration._opencode_native_launch_config(
        session_id="conv_plain",
        server_client=_SnapshotClient({"workspace": "/tmp/repo"}),  # type: ignore[arg-type]
    )
    assert cfg.fork_source_id is None
    assert cfg.fork_source_external_id is None
    assert cfg.fork_carry_history is False


def _fork_config(**overrides: Any) -> _OpenCodeNativeLaunchConfig:
    values: dict[str, Any] = {
        "workspace": Path("/repo"),
        "policy_server_url": "http://127.0.0.1:8123",
        "terminal_launch_args": None,
        "model_override": None,
        "external_session_id": None,
        "fork_carry_history": True,
        "fork_source_id": "conv_source",
        "fork_source_external_id": "ses_src",
    }
    values.update(overrides)
    return _OpenCodeNativeLaunchConfig(**values)


@pytest.fixture
def bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(opencode_bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    return tmp_path / "opencode-native"


def _seed_source(workspace: str, bridge_session: str = "ses_src") -> None:
    import sqlite3

    source_dir = opencode_bridge.prepare_bridge_dir("conv_source")
    with sqlite3.connect(opencode_db_path_for_bridge_dir(source_dir)) as conn:
        conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_suspended INTEGER)")
        conn.execute("INSERT INTO session_v2 VALUES ('ses_src', NULL)")
        # The source's server still claims the session its TUI is on.
        conn.execute("INSERT OR IGNORE INTO session_v2 VALUES (?, 1)", (bridge_session,))
    conn.close()
    write_bridge_state(
        source_dir,
        OpenCodeNativeBridgeState(
            session_id="conv_source",
            server_base_url="http://127.0.0.1:1",
            opencode_session_id=bridge_session,
            workspace=workspace,
        ),
    )


@pytest.mark.parametrize(
    "bridge_session,relaunching",
    [("ses_src", False), ("ses_switched_in_tui", False), ("ses_switched_in_tui", True)],
)
def test_prepare_native_fork_copies_source_db(
    bridge_root: Path, bridge_session: str, relaunching: bool
) -> None:
    """The clone forks the session the source's TUI is on, not its first one."""
    import sqlite3

    _seed_source("/repo", bridge_session)
    if relaunching:
        retire_bridge_state(opencode_bridge.bridge_dir_for_bridge_id("conv_source"))
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    source_session = _prepare_opencode_native_fork(
        _fork_config(), bridge_dir=clone_dir, workspace="/repo"
    )

    assert source_session == bridge_session
    with sqlite3.connect(opencode_db_path_for_bridge_dir(clone_dir)) as conn:
        claims = dict(conn.execute("SELECT id, time_suspended FROM session_v2").fetchall())
    conn.close()
    assert source_session in claims and claims[source_session] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"external_session_id": "ses_own"},
        {"fork_carry_history": False},
        {"fork_source_id": None},
        {"fork_source_external_id": None},
        {"fork_source_external_id": "0b8f-claude-uuid"},
    ],
)
def test_prepare_native_fork_skips_without_directive(
    bridge_root: Path, overrides: dict[str, Any]
) -> None:
    _seed_source("/repo")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    assert (
        _prepare_opencode_native_fork(
            _fork_config(**overrides), bridge_dir=clone_dir, workspace="/repo"
        )
        is None
    )
    assert not opencode_db_path_for_bridge_dir(clone_dir).exists()


@pytest.mark.parametrize("relaunching", [False, True])
def test_prepare_native_fork_skips_other_workspace(bridge_root: Path, relaunching: bool) -> None:
    _seed_source("/elsewhere")
    if relaunching:
        retire_bridge_state(opencode_bridge.bridge_dir_for_bridge_id("conv_source"))
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    assert (
        _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
        is None
    )
    assert not opencode_db_path_for_bridge_dir(clone_dir).exists()


def test_prepare_native_fork_keeps_an_existing_clone_db(bridge_root: Path) -> None:
    """A relaunch before the clone saved its session id must not wipe its turns."""
    import sqlite3

    _seed_source("/repo", "ses_switched_in_tui")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")
    assert (
        _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
        == "ses_switched_in_tui"
    )
    clone_db = opencode_db_path_for_bridge_dir(clone_dir)
    with sqlite3.connect(clone_db) as conn:
        conn.execute("INSERT INTO session_v2 VALUES ('ses_clone', NULL)")
    conn.close()
    # Before the retry, the source's TUI switches to a session the staged copy lacks.
    source_dir = opencode_bridge.bridge_dir_for_bridge_id("conv_source")
    with sqlite3.connect(opencode_db_path_for_bridge_dir(source_dir)) as conn:
        conn.execute("INSERT INTO session_v2 VALUES ('ses_after_staging', 1)")
    conn.close()
    update_opencode_session_id(source_dir, "ses_after_staging")

    relaunched = _prepare_opencode_native_fork(
        _fork_config(), bridge_dir=clone_dir, workspace="/repo"
    )

    assert relaunched == "ses_switched_in_tui"
    with sqlite3.connect(clone_db) as conn:
        ids = {row[0] for row in conn.execute("SELECT id FROM session_v2")}
    conn.close()
    assert ids == {"ses_src", "ses_switched_in_tui", "ses_clone"}


def test_prepare_native_fork_skips_unreachable_source(bridge_root: Path) -> None:
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")
    assert (
        _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
        is None
    )


@pytest.mark.parametrize(
    "args,expected",
    [
        (["--auto"], []),
        (["--standalone", "--continue", "-c"], []),
        (["--server", "http://x", "--session", "ses_1", "-s", "ses_2"], []),
        (["--server=http://x", "--session=ses_1"], []),
        (["--prompt", "hi", "--log-level", "debug"], ["--prompt", "hi", "--log-level", "debug"]),
        (["--auto", "--prompt", "hi"], ["--prompt", "hi"]),
    ],
)
def test_sanitize_opencode_tui_args(args: list[str], expected: list[str]) -> None:
    assert _sanitize_opencode_tui_args(args) == expected


def test_auto_create_opencode_terminal_accepts_fresh() -> None:
    parameter = inspect.signature(orchestration._auto_create_opencode_terminal).parameters["fresh"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False


def test_auto_create_opencode_terminal_has_no_v1_session_calls() -> None:
    source = inspect.getsource(orchestration._auto_create_opencode_terminal)
    assert "create_session({" not in source, "v1 dict-payload create_session must be gone"
    assert "_resolve_opencode_session(" in source
    assert "_prepare_opencode_native_fork" in source
    assert "_sanitize_opencode_tui_args(" in source


@pytest.mark.parametrize(
    "model,expected",
    [
        ("anthropic/claude-sonnet-4-5", {"providerID": "anthropic", "id": "claude-sonnet-4-5"}),
        ("omnigent/omnigent/literal", {"providerID": "omnigent", "id": "omnigent/literal"}),
        ("openai/gpt-5#high", {"providerID": "openai", "id": "gpt-5", "variant": "high"}),
        (None, None),
        ("no-provider", None),
        ("/missing-provider", None),
        ("openai/", None),
    ],
)
def test_opencode_model_ref(model: str | None, expected: dict[str, str] | None) -> None:
    assert _opencode_model_ref(model) == expected


def test_model_options_from_v2_catalog() -> None:
    catalog = [
        {
            "id": "glm-5.2",
            "modelID": "glm-5.2",
            "providerID": "opencode-go",
            "name": "GLM 5.2",
            "status": "active",
            "enabled": True,
        },
        {
            "id": "old",
            "modelID": "old",
            "providerID": "openai",
            "name": "Old",
            "status": "deprecated",
            "enabled": True,
        },
        {
            "id": "off",
            "modelID": "off",
            "providerID": "openai",
            "name": "Off",
            "status": "active",
            "enabled": False,
        },
        {
            "id": "glm-5.2",
            "modelID": "glm-5.2",
            "providerID": "opencode-go",
            "name": "dup",
            "status": "active",
            "enabled": True,
        },
        {"providerID": "broken"},
    ]
    assert _opencode_model_options_from_catalog(catalog) == [
        {
            "id": "opencode-go/glm-5.2",
            "model": "glm-5.2",
            "providerID": "opencode-go",
            "displayName": "opencode-go/glm-5.2",
            "name": "GLM 5.2",
            "isDefault": False,
        }
    ]
