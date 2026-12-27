"""Tests for native Antigravity bridge state helpers."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod
from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR,
    ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    AgyMessageNotSentError,
    AntigravityNativeBridgeState,
    agy_gemini_dir,
    agy_home_dir,
    agy_no_turn_command,
    agy_turn_on_screen,
    build_antigravity_native_spawn_env,
    build_mcp_config,
    clear_bridge_state,
    clear_recorded_agy_workspace_trust,
    ensure_agy_feedback_survey_disabled,
    ensure_agy_onboarding_complete,
    inject_user_message_via_tui,
    prepare_bridge_dir,
    read_bridge_state,
    read_tmux_info,
    seed_isolated_agy_home,
    send_interaction_keys_via_tui,
    update_conversation_id,
    write_agent_instructions,
    write_bridge_state,
    write_mcp_bridge_config,
    write_mcp_config,
    write_tmux_target,
)
from omnigent.inner.terminal import TerminalInstance
from omnigent.process_logging import data_dir
from tests._helpers.native_bridge import write_dead_owner_marker

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_active_turn(bridge_dir: Path, active_turn_id: str | None) -> None:
    """
    Write bridge state with a given active turn id.

    :param bridge_dir: Native Antigravity bridge directory.
    :param active_turn_id: Active turn id to seed, e.g. ``"turn_1"``,
        or ``None`` for no running turn.
    :returns: None.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id="conv_test",
            conversation_id="conv_agy_test",
            active_turn_id=active_turn_id,
        ),
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Create an isolated bridge directory rooted under ``tmp_path``.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: Prepared bridge directory.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    return prepare_bridge_dir("bridge_test")


# ---------------------------------------------------------------------------
# State roundtrip
# ---------------------------------------------------------------------------


def test_state_roundtrip_full(bridge_dir: Path) -> None:
    """
    Written state reads back equal, including active_turn_id when set.

    Guards the full field set: a dropped or renamed field would cause the
    harness or forwarder to read stale/None values and lose track of the
    conversation.
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc123",
        conversation_id="agy_conv_xyz",
        active_turn_id="turn_abc123",
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back == state


def test_state_roundtrip_active_turn_none(bridge_dir: Path) -> None:
    """
    Written state with active_turn_id=None reads back with active_turn_id=None.

    Guards the idle state: the default field value must survive the JSON
    roundtrip so the forwarder does not wrongly report a running turn.
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc123",
        conversation_id="agy_conv_xyz",
        active_turn_id=None,
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back == state
    assert read_back is not None
    assert read_back.active_turn_id is None


def test_completed_turn_marker_roundtrips_and_clears(bridge_dir: Path) -> None:
    """The reader's completion marker is scoped to the current bridge launch."""
    cascade_id = "90468e33-38c3-4e48-ae9f-03c843196227"
    user_input_time = "2026-06-01T12:00:00Z"

    _mod.record_completed_agy_turn(
        bridge_dir, cascade_id=cascade_id, last_user_input_time=user_input_time
    )

    assert _mod.read_completed_agy_turn(bridge_dir) == (cascade_id, user_input_time)
    clear_bridge_state(bridge_dir)
    assert _mod.read_completed_agy_turn(bridge_dir) is None


def test_state_roundtrip_conversation_id(bridge_dir: Path) -> None:
    """
    The conversation_id field roundtrips verbatim.

    The forwarder discovers agy's real UUID and writes it here; a dropped or
    mangled value would break resume (which reads this id back to pass to
    ``agy --conversation``).
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc",
        conversation_id="68caaeac-2eaf-4e2c-9b95-721b022f4903",
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back is not None
    assert read_back.conversation_id == "68caaeac-2eaf-4e2c-9b95-721b022f4903"


# ---------------------------------------------------------------------------
# legacy agy_pid key (removed field)
# ---------------------------------------------------------------------------


def test_read_bridge_state_ignores_legacy_agy_pid_key(bridge_dir: Path) -> None:
    """
    A legacy state.json carrying the removed ``agy_pid`` key reads back fine.

    The ``agy_pid`` field was removed (agy is launched under
    ``tmux_start_on_attach`` so no pid exists at launch; the executor always
    discovers the connect-RPC port at injection time). A state file written by
    an older build must not crash the reader; the obsolete key is ignored and
    the remaining fields parse normally.

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "conversation_id": "agy_conv",
                "active_turn_id": "turn_1",
                "agy_pid": 72753,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.session_id == "conv_abc"
    assert state.conversation_id == "agy_conv"
    assert state.active_turn_id == "turn_1"
    assert not hasattr(state, "agy_pid")


def test_write_bridge_state_omits_agy_pid_key(bridge_dir: Path) -> None:
    """
    Written state.json never contains an ``agy_pid`` key.

    The field was removed, so a fresh write must not re-introduce it (a stray
    key would mislead any tooling that still inspects the file).

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_abc", conversation_id="agy_conv"),
    )
    raw = json.loads((bridge_dir / "state.json").read_text(encoding="utf-8"))
    assert "agy_pid" not in raw


# ---------------------------------------------------------------------------
# read_bridge_state — None branches
# ---------------------------------------------------------------------------


def test_read_bridge_state_missing_dir_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Reading from a non-existent bridge directory returns None.

    Guards startup safety: if the harness starts before the wrapper has
    written state, the caller must gracefully wait rather than crash.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    missing = prepare_bridge_dir("never_written")
    # Don't write any state — the directory exists but state.json does not.
    assert read_bridge_state(missing) is None


def test_read_bridge_state_corrupt_json_returns_none(bridge_dir: Path) -> None:
    """
    Corrupt JSON in state.json returns None, not an exception.

    Guards partial-write resilience: if the file is truncated mid-write
    the reader must degrade gracefully rather than crash the harness.
    """
    (bridge_dir / "state.json").write_text("{not valid json", encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_missing_required_fields_returns_none(bridge_dir: Path) -> None:
    """
    JSON missing required fields returns None.

    Guards schema enforcement: an incomplete state (e.g. old format) must
    not be returned as a partially-valid object that causes attribute errors.
    """
    (bridge_dir / "state.json").write_text('{"session_id": "conv_abc"}\n', encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_missing_conversation_id_returns_none(bridge_dir: Path) -> None:
    """
    JSON missing conversation_id returns None.

    conversation_id is required (the forwarder/resume both depend on it); a
    state lacking it must be rejected rather than returned with an empty id.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps({"session_id": "conv_abc", "active_turn_id": None}) + "\n",
        encoding="utf-8",
    )
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_empty_conversation_id_returns_none(bridge_dir: Path) -> None:
    """
    An empty-string conversation_id returns None.

    Guards the non-empty contract: an empty id never names a real agy brain
    dir, so it must be rejected rather than handed to resume.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "conversation_id": "",
                "active_turn_id": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_ignores_legacy_sidecar_fields(bridge_dir: Path) -> None:
    """
    Legacy state.json carrying removed fields still reads back via the current
    (reduced) schema.

    Guards forward-compat across the Task 12 cutover: a state file written by a
    prior build must not crash the reader. This covers the removed sidecar_port /
    data_dir fields AND the durable read cursor (forwarded_step_index /
    forwarded_steps) the transcript forwarder persisted before the RPC reader
    superseded it — all obsolete keys are simply ignored.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "sidecar_port": 9000,
                "conversation_id": "agy_conv",
                "data_dir": "/tmp/data",
                "active_turn_id": None,
                # Retired durable cursor keys (Task 12 cutover): a forwarder-era
                # state.json carries these; the reader must tolerate + drop them.
                "forwarded_step_index": 14,
                "forwarded_steps": [0, 2, 14],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.session_id == "conv_abc"
    assert state.conversation_id == "agy_conv"
    assert state.active_turn_id is None
    # The retired cursor fields are gone from the dataclass entirely.
    assert not hasattr(state, "forwarded_step_index")
    assert not hasattr(state, "forwarded_steps")


# ---------------------------------------------------------------------------
# build_antigravity_native_spawn_env
# ---------------------------------------------------------------------------


def test_build_spawn_env_sets_both_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    build_antigravity_native_spawn_env sets both required env vars.

    The harness executor depends on both env vars being present to locate the
    bridge directory and correlate the request session. A missing var would
    leave the executor unable to read state or match the session.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env = build_antigravity_native_spawn_env("conv_abc123")
    assert ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR in env
    assert ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR in env
    assert env[ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR] == "conv_abc123"


def test_build_spawn_env_bridge_id_defaults_to_conversation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    When bridge_id is None, the conversation_id is used as the bridge_id.

    Guards the default behaviour: the bridge dir must be deterministic even
    when no explicit bridge_id label is attached to the conversation.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env_default = build_antigravity_native_spawn_env("conv_abc123")
    env_explicit = build_antigravity_native_spawn_env("conv_abc123", bridge_id="conv_abc123")
    assert (
        env_default[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
        == env_explicit[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
    )


def test_build_spawn_env_explicit_bridge_id_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An explicit bridge_id produces a different bridge dir than the conversation_id.

    Guards bridge isolation: two conversations sharing a bridge_id (label-based
    routing) must resolve to the same directory, while distinct ids must not
    collide.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env_conv = build_antigravity_native_spawn_env("conv_abc123")
    env_bridge = build_antigravity_native_spawn_env("conv_abc123", bridge_id="bridge_xyz")
    assert (
        env_conv[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
        != env_bridge[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
    )


# ---------------------------------------------------------------------------
# prepare_bridge_dir permissions
# ---------------------------------------------------------------------------


def test_prepare_bridge_dir_creates_0o700_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    prepare_bridge_dir creates the directory with mode 0o700.

    Guards filesystem privacy: bridge dirs contain auth tokens and session
    ids. A wider mode (e.g. 0o755) would expose those to other local users.
    """
    import stat

    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    bd = prepare_bridge_dir("bridge_perms_test")
    assert bd.is_dir()
    mode = stat.S_IMODE(bd.stat().st_mode)
    assert mode == 0o700


# ---------------------------------------------------------------------------
# update_conversation_id
# ---------------------------------------------------------------------------


def test_update_conversation_id_mutates_correctly(bridge_dir: Path) -> None:
    """
    update_conversation_id updates the conversation_id and active_turn_id.

    Guards conversation rotation: when agy creates a fresh conversation while
    the Omnigent session stays the same, the bridge must reflect the new id.
    """
    _seed_active_turn(bridge_dir, "turn_old")
    assert update_conversation_id(bridge_dir, "agy_conv_new", active_turn_id="turn_fresh") is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "agy_conv_new"
    assert state.active_turn_id == "turn_fresh"


def test_update_conversation_id_clears_active_turn_by_default(bridge_dir: Path) -> None:
    """
    update_conversation_id with no active_turn_id clears the active turn.

    Guards the default: a new conversation starts with no active turn unless
    the caller explicitly supplies one.
    """
    _seed_active_turn(bridge_dir, "turn_old")
    assert update_conversation_id(bridge_dir, "agy_conv_new") is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "agy_conv_new"
    assert state.active_turn_id is None


def test_update_conversation_id_returns_false_and_warns_when_no_state(
    bridge_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    update_conversation_id returns False and WARNs when there is no state.

    Guards observability (Fix C): on a missing/invalid state file the real
    cascade id must NOT be silently dropped — the function returns ``False`` and
    logs a WARNING naming the dropped id so the cold-start caller can report that
    the reader will stay bound to the ``agy_conv_*`` placeholder.
    """
    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.antigravity_native.bridge"):
        result = update_conversation_id(bridge_dir, "agy_conv_new")  # empty bridge dir
    assert result is False
    assert read_bridge_state(bridge_dir) is None
    # The WARNING names the dropped conversation id.
    assert any(
        record.levelno == logging.WARNING and "agy_conv_new" in record.getMessage()
        for record in caplog.records
    )


def test_update_conversation_id_expect_placeholder_replaces_a_placeholder(
    bridge_dir: Path,
) -> None:
    """With ``expect_placeholder`` an ``agy_conv_*`` placeholder is still replaced."""
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_test", conversation_id="agy_conv_seed"),
    )
    assert update_conversation_id(bridge_dir, "conv_agy_real", expect_placeholder=True) is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "conv_agy_real"


def test_update_conversation_id_expect_placeholder_keeps_a_real_id(bridge_dir: Path) -> None:
    """
    With ``expect_placeholder`` a real id already in state is never replaced.

    Guards the race between a cold-start and the reader's placeholder recovery:
    the writer that loses must not clobber the other's live binding.
    """
    _seed_active_turn(bridge_dir, "turn_live")
    assert update_conversation_id(bridge_dir, "conv_agy_other", expect_placeholder=True) is False
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "conv_agy_test"
    assert state.active_turn_id == "turn_live"


@pytest.mark.parametrize(
    ("second_writer", "expected_results", "expected_conversation_id"),
    [
        pytest.param(
            "update", {"first": True, "second": False}, "conv_agy_first", id="racing-update"
        ),
        pytest.param("recreate", {"first": True}, "agy_conv_relaunch", id="terminal-recreation"),
    ],
)
def test_update_conversation_id_expect_placeholder_serializes_racing_writers(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_writer: str,
    expected_results: dict[str, bool],
    expected_conversation_id: str,
) -> None:
    """
    A guarded update paused before its write holds off other bridge-state writers.
    A second update waits and keeps the first's id; a terminal recreation waits,
    then clears and reseeds, so its new placeholder survives.

    Guards cold-start vs reader recovery, and a recovery worker that outlives its
    cancelled reader: all are threads of one process.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_test", conversation_id="agy_conv_seed"),
    )
    first_is_writing = threading.Event()
    release_first = threading.Event()
    original_write = _mod.write_bridge_state

    def paused_write(path: Path, state: AntigravityNativeBridgeState) -> None:
        if state.conversation_id == "conv_agy_first":
            first_is_writing.set()
            assert release_first.wait(5), "the first writer was never released"
        original_write(path, state)

    monkeypatch.setattr(_mod, "write_bridge_state", paused_write)
    results: dict[str, bool] = {}

    def write(name: str) -> None:
        results[name] = update_conversation_id(
            bridge_dir, f"conv_agy_{name}", expect_placeholder=True
        )

    def recreate_terminal() -> None:
        clear_bridge_state(bridge_dir)
        write_bridge_state(
            bridge_dir,
            AntigravityNativeBridgeState(
                session_id="conv_test", conversation_id="agy_conv_relaunch"
            ),
        )

    first = threading.Thread(target=write, args=("first",))
    if second_writer == "update":
        second = threading.Thread(target=write, args=("second",))
    else:
        second = threading.Thread(target=recreate_terminal)
    try:
        first.start()
        assert first_is_writing.wait(5)
        second.start()
        second.join(0.3)
        assert second.is_alive(), "the second writer must wait for the first to finish"
    finally:
        release_first.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)

    assert results == expected_results
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == expected_conversation_id


# ---------------------------------------------------------------------------
# clear_bridge_state
# ---------------------------------------------------------------------------


def test_clear_bridge_state_removes_state(bridge_dir: Path) -> None:
    """
    clear_bridge_state removes state.json so read_bridge_state returns None.

    Guards stale-state cleanup: before a new agy launch the old state must
    be removed so the harness waits for the new state instead of reading
    stale sidecar coordinates.
    """
    _seed_active_turn(bridge_dir, None)
    assert read_bridge_state(bridge_dir) is not None
    clear_bridge_state(bridge_dir)
    assert read_bridge_state(bridge_dir) is None


def test_clear_bridge_state_noop_when_absent(bridge_dir: Path) -> None:
    """
    clear_bridge_state is a no-op when state.json does not exist.

    Guards idempotency: calling clear before the first write must not raise.
    """
    clear_bridge_state(bridge_dir)  # must not raise


# ---------------------------------------------------------------------------
# Onboarding marker (ensure_agy_onboarding_complete)
# ---------------------------------------------------------------------------

_COMPLETE_STATE = {
    "consumerOnboardingComplete": True,
    "enterpriseOnboardingComplete": False,
    "onboardingComplete": True,
}


@pytest.fixture
def agy_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Redirect the agy onboarding marker into an isolated temp HOME.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The (not-yet-created) marker path under ``tmp_path``.
    """
    marker = tmp_path / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    monkeypatch.setattr(_mod, "_AGY_ONBOARDING_MARKER", marker)
    return marker


def test_ensure_onboarding_writes_marker_and_parents_when_absent(agy_marker: Path) -> None:
    """
    A fresh host (no marker, no cache dir) gets the complete-state file written.

    Guards the core wizard-suppression: agy reads ``onboardingComplete: true`` and
    skips the first-run TUI, and the nested ``cache/`` parents are created.
    """
    assert not agy_marker.exists()
    ensure_agy_onboarding_complete()
    assert agy_marker.is_file()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_is_idempotent_no_rewrite(agy_marker: Path) -> None:
    """
    When all three keys are already complete the file is left byte-for-byte intact.

    Pre-write a non-canonical encoding (custom key order, no trailing newline); a
    returning user's agy state must not be churned, so an early return — not a
    re-serialize — is required.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    original = '{"onboardingComplete": true, "consumerOnboardingComplete": true, "enterpriseOnboardingComplete": false}'  # noqa: E501
    agy_marker.write_text(original, encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert agy_marker.read_text(encoding="utf-8") == original


def test_ensure_onboarding_preserves_unknown_keys_and_completes(agy_marker: Path) -> None:
    """
    A partial/older marker is upgraded: unknown keys survive, the gate flips True.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text(json.dumps({"custom": 7, "onboardingComplete": False}), encoding="utf-8")
    ensure_agy_onboarding_complete()
    result = json.loads(agy_marker.read_text(encoding="utf-8"))
    assert result["custom"] == 7
    assert result["onboardingComplete"] is True
    assert result["consumerOnboardingComplete"] is True
    assert result["enterpriseOnboardingComplete"] is False


def test_ensure_onboarding_overwrites_corrupt_file(agy_marker: Path) -> None:
    """
    A non-JSON marker (regenerable, non-secret cache) is overwritten, not raised on.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text("not json {{{", encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_overwrites_non_object_json(agy_marker: Path) -> None:
    """
    Valid-but-non-object JSON (e.g. a list) is treated as absent and replaced.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text("[1, 2, 3]", encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_normalises_numeric_truthy_values(agy_marker: Path) -> None:
    """
    A marker storing numeric 1/0 (which ``==`` True/False in Python) is rewritten
    to real JSON booleans — the early-return uses identity, not equality, so a
    numeric file is not mistaken for the boolean complete-state.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text(
        json.dumps(
            {
                "consumerOnboardingComplete": 1,
                "enterpriseOnboardingComplete": 0,
                "onboardingComplete": 1,
            }
        ),
        encoding="utf-8",
    )
    ensure_agy_onboarding_complete()
    result = json.loads(agy_marker.read_text(encoding="utf-8"))
    assert result["onboardingComplete"] is True
    assert result["consumerOnboardingComplete"] is True
    assert result["enterpriseOnboardingComplete"] is False


def test_ensure_onboarding_raises_when_marker_dir_unwritable(agy_marker: Path) -> None:
    """
    An un-creatable marker directory surfaces OSError (fail-loud), not a silent
    skip — a missing marker would otherwise hang agy on the wizard.
    """
    # Put a regular FILE where the ``cache`` directory must be so mkdir() fails.
    agy_marker.parent.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.parent.write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError):
        ensure_agy_onboarding_complete()


def test_ensure_onboarding_overwrites_non_utf8_file(agy_marker: Path) -> None:
    """
    A non-UTF-8 marker is treated as corrupt and regenerated, not raised on —
    UnicodeDecodeError is a ValueError, caught alongside JSONDecodeError.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_bytes(b"\xff\xfe\x00 not utf-8 \x80\x81")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


# ---------------------------------------------------------------------------
# tmux target advertisement (write_tmux_target / read_tmux_info)
# ---------------------------------------------------------------------------


def test_write_read_tmux_target_roundtrip(tmp_path: Path) -> None:
    """A written tmux target reads back with its socket path and pane target."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/omnigent-x/tmux.sock"),
        tmux_target="main",
    )
    info = read_tmux_info(bridge_dir)
    assert info == {"socket_path": "/tmp/omnigent-x/tmux.sock", "tmux_target": "main"}


def test_read_tmux_info_missing_returns_none(tmp_path: Path) -> None:
    """A bridge dir with no ``tmux.json`` yields ``None`` (not an error)."""
    assert read_tmux_info(tmp_path / "bridge") is None


def test_read_tmux_info_rejects_malformed_json(tmp_path: Path) -> None:
    """A corrupt ``tmux.json`` is treated as absent rather than raising."""
    bridge_dir = prepare_bridge_dir("bridge_malformed")
    (bridge_dir / "tmux.json").write_text("{not json", encoding="utf-8")
    assert read_tmux_info(bridge_dir) is None


def test_read_tmux_info_rejects_missing_fields(tmp_path: Path) -> None:
    """A ``tmux.json`` lacking a non-empty target/socket is rejected."""
    bridge_dir = prepare_bridge_dir("bridge_partial")
    (bridge_dir / "tmux.json").write_text(json.dumps({"socket_path": "/s"}), encoding="utf-8")
    assert read_tmux_info(bridge_dir) is None
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "", "tmux_target": "main"}), encoding="utf-8"
    )
    assert read_tmux_info(bridge_dir) is None


def test_clear_bridge_state_removes_tmux_json(tmp_path: Path) -> None:
    """
    Clearing runtime state also drops the advertised tmux pane and any noted trust menu.

    A relaunch opens a new pane (and, after a host restart, a new socket), so a
    surviving ``tmux.json`` would let the executor bootstrap the first turn
    against the prior run's pane, and the prior run's menu is not the new run's.
    """
    bridge_dir = prepare_bridge_dir("bridge_clear")
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_1", conversation_id="cid-1"),
    )
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/a/tmux.sock"), tmux_target="main")
    (bridge_dir / "trust_pending.json").write_text("{}", encoding="utf-8")
    assert read_tmux_info(bridge_dir) is not None
    clear_bridge_state(bridge_dir)
    assert read_bridge_state(bridge_dir) is None
    assert read_tmux_info(bridge_dir) is None
    assert not (bridge_dir / "trust_pending.json").exists()


# ---------------------------------------------------------------------------
# Paste payload encoding + submit needle
# ---------------------------------------------------------------------------


def test_paste_payload_bytes_maps_newlines_to_cr_and_strips_controls() -> None:
    """
    Newlines become CR (so the TUI keeps multi-line input as data under
    bracketed paste), tabs are kept, and other control bytes are dropped (a
    stray ESC would close the bracketed paste early).
    """
    payload = _mod._paste_payload_bytes("a\nb\r\nc\td\x1b\x00e")
    # \n and \r\n both collapse to a single CR; \t kept; ESC + NUL dropped.
    assert payload == b"a\rb\rc\tde"


def test_submit_needle_uses_first_substantial_line() -> None:
    """The needle is the first line with >=4 non-space chars, capped at 24."""
    needle = _mod._submit_needle("  \nHello there, this is a long first line")
    assert needle == "Hello there, this is a l"
    assert _mod._submit_needle("hi") == ""


# ---------------------------------------------------------------------------
# First-turn TUI delivery (inject_user_message_via_tui)
# ---------------------------------------------------------------------------


@pytest.fixture
def _fast_tmux_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the TUI delivery polls/timeouts so subprocess tests run fast."""
    monkeypatch.setattr(_mod, "_TMUX_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(_mod, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(_mod, "_PASTE_COMMIT_TIMEOUT_S", 0.3)
    monkeypatch.setattr(_mod, "_SUBMIT_VERIFY_TIMEOUT_S", 0.1)
    monkeypatch.setattr(_mod, "_STEER_VERIFY_TIMEOUT_S", 0.1)
    monkeypatch.setattr(_mod, "_VERIFY_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_INTERVAL_S", 0.0)
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 5.0)
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 0.05)


def test_inject_user_message_via_tui_happy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    The delivery clears, pastes via buffer, and submits with a verified Enter.

    The fake models agy's TUI: idle (``? for shortcuts``) before the paste, the
    draft visible after the paste, and a running turn (``esc to cancel``) once
    Enter submits — exercising the readiness, paste-commit, and submit-verify
    gates that a static pane would stall.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    loaded: list[bytes] = []
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Record delivery calls; drive the simulated agy input box."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded.append(Path(cmd[-1]).read_bytes())
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    # The box is empty, so nothing clears it: load-buffer, paste-buffer, Enter.
    assert len(captured) == 3, f"expected 3 delivery calls, got {captured}"
    load, paste, submit = captured
    assert loaded == [b"Reply with exactly WORKING\r"]
    assert load == [
        "tmux",
        "-S",
        "/tmp/ex/tmux.sock",
        "load-buffer",
        "-b",
        "omnigent-agy-paste",
        load[-1],  # the temp paste file path (unlinked after the paste)
    ]
    assert paste == [
        "tmux",
        "-S",
        "/tmp/ex/tmux.sock",
        "paste-buffer",
        "-p",
        "-d",
        "-b",
        "omnigent-agy-paste",
        "-t",
        "main",
    ]
    assert submit == ["tmux", "-S", "/tmp/ex/tmux.sock", "send-keys", "-t", "main", "Enter"]


def test_inject_user_message_via_tui_resends_enter_when_coalesced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A first Enter folded into the paste burst is re-sent until the turn starts.

    The fake leaves the pane idle after the first Enter (the submit was
    swallowed) and starts the turn only on the second — the delivery must not
    give up after one Enter.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    enters = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Activate the turn only on the second Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> hi there\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            if enters["n"] >= 2:
                tui["pane"] = "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="hi there", timeout_s=0.5)
    assert enters["n"] == 2, "expected the submit Enter to be re-sent once"


def test_inject_user_message_via_tui_accepts_changed_active_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    The submit is confirmed when the draft leaves the composer, even if the
    running footer text differs from the known marker.

    A future agy build could rename the running footer or a narrow pane could
    truncate it; delivery must key off draft disappearance instead.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "hello there"
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Idle until Enter; then a non-idle footer that is NOT the known marker."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \n(generating response, press the cancel key to stop)"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)


def test_inject_user_message_via_tui_status_line_pane_delivers_without_readiness_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A composer whose footer is a status line is ready at once, not after the timeout.

    A user ``statusLine`` replaces agy's footer row in every state, so neither
    footer marker appears. The mounted prompt box must still count as ready, and
    the idle turn is submitted with Enter.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "hello from the web"
    separator = "─" * 80
    submit_keys: list[str] = []
    tui = {"pane": f"{separator}\n> \n{separator}\n  Hindsight"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Status-line footer throughout; the turn starts generating after Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"{separator}\n> {content}\n{separator}\n  Hindsight"
        if "send-keys" in cmd and cmd[-1] in ("Enter", "M-m"):
            submit_keys.append(cmd[-1])
            tui["pane"] = (
                f"> {content}\n⣾  Generating...\n{separator}\n>\n{separator}\n  Hindsight"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    readiness_timeout_s = 10.0
    started = time.monotonic()
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=readiness_timeout_s)
    assert time.monotonic() - started < readiness_timeout_s / 4
    assert submit_keys == ["Enter"]
    # A booting pane with no composer yet is still not ready.
    assert not _mod._agy_composer_ready("Loading...\n")


@pytest.mark.parametrize(
    "running_pane",
    [
        "> {draft}\nesc to cancel",
        "> {draft}\n  Press up to edit queued messages ... Gemini 4 Neon · high",
        "⣾  Generating...\n" + "─" * 60 + "\n> {draft}\n" + "─" * 60 + "\n  Hindsight",
    ],
    ids=["active-footer", "queued-footer", "activity-row-under-status-line"],
)
def test_inject_user_message_via_tui_mid_turn_steers_with_one_alt_m(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    running_pane: str,
) -> None:
    """
    A follow-up delivered while agy is mid-turn is sent with one Alt+M, never Enter.

    A turn is running: the footer is ``esc to cancel``, the queued-message hint
    that replaces it once a follow-up is queued, or a status line under a
    ``Generating...`` row. Enter would only queue the draft until agy's current
    step ends; Alt+M sends it into the running turn. The delivery must still pass
    readiness (not waiting for an idle footer that will not appear), paste, and
    submit a single best-effort key without spinning the retry budget or raising.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    submit_keys: list[str] = []
    tui = {"pane": running_pane.format(draft="")}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy stays mid-turn, and the draft clears after the steer key."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = running_pane.format(draft="steer me")
        if "send-keys" in cmd and cmd[-1] in ("Enter", "M-m"):
            submit_keys.append(cmd[-1])
            tui["pane"] = running_pane.format(draft="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="steer me", timeout_s=0.5)
    assert submit_keys == ["M-m"], "mid-turn submit must send exactly one Alt+M and no Enter"


def test_inject_user_message_via_tui_mid_turn_falls_back_to_enter_without_alt_m(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    When Alt+M leaves the draft in agy's composer, one Enter queues it instead.

    Models an agy build without the Alt+M binding: the steer key does nothing, so
    the message would be silently lost; Enter's queue-until-step-end is the floor.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    submit_keys: list[str] = []
    tui = {"pane": "> \nesc to cancel"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy stays mid-turn; only Enter takes the draft out of the composer."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> steer me\nesc to cancel"
        if "send-keys" in cmd and cmd[-1] in ("Enter", "M-m"):
            submit_keys.append(cmd[-1])
            if cmd[-1] == "Enter":
                tui["pane"] = "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="steer me", timeout_s=0.5)
    assert submit_keys == ["M-m", "Enter"], "an ignored Alt+M must fall back to one Enter"


def test_inject_user_message_via_tui_ignores_transcript_echo_after_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    The submitted prompt remaining in transcript history is not a stuck draft.

    Claude/Kiro-style verification must scope matching to agy's live composer.
    After Enter, agy echoes the prompt above a fresh empty composer; matching the
    whole pane would falsely retry Enter and could submit an empty follow-up.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply exactly: transcript echo ok"
    enters = {"n": 0}
    separator = "────────────────────────────────────────────────────────────────────────────────"
    tui = {"pane": f"{separator}\n>\n{separator}\n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """After Enter, keep the prompt only in transcript history."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"{separator}\n> {content}\n{separator}\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            tui["pane"] = (
                f"{separator}\n> {content}\n⣾  Generating...\n{separator}\n"
                f">\n{separator}\nesc to cancel"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)
    assert enters["n"] == 1


def test_inject_user_message_via_tui_raises_when_target_never_advertised(
    tmp_path: Path,
) -> None:
    """No ``tmux.json`` → a loud RuntimeError (the turn must not silently vanish)."""
    with pytest.raises(RuntimeError, match="tmux target was not advertised"):
        inject_user_message_via_tui(tmp_path / "bridge", content="hi", timeout_s=0.0)


def test_inject_user_message_via_tui_raises_when_session_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A dead tmux pane (agy TUI exited) fails fast with a restart hint."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """has-session reports the pane is gone."""
        del kwargs
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no longer running"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)


@pytest.mark.parametrize("alive_checks", [1, 2], ids=["at-submit-guard", "at-first-attempt"])
def test_inject_user_message_via_tui_raises_when_session_dies_before_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    alive_checks: int,
) -> None:
    """
    A TUI that exits between the readiness check and the submit fails fast.

    The entry liveness check passes, but ``_submit_and_verify`` re-checks before
    each Enter — so a pane that dies after the paste raises the specific
    "exited before the message could be submitted" error instead of spinning the
    full submit budget and then blaming paste-coalescing. No Enter went out, so
    the message is reported as one agy never got.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    has_session_calls = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}
    enters: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Alive for the entry gate, then (at-first-attempt) the submit guard; dead after."""
        del kwargs
        if "has-session" in cmd:
            has_session_calls["n"] += 1
            alive = has_session_calls["n"] <= alive_checks
            return SimpleNamespace(returncode=0 if alive else 1, stdout="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> draft message\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters.append("Enter")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(
        AgyMessageNotSentError, match="exited before the message could be submitted"
    ):
        inject_user_message_via_tui(bridge_dir, content="draft message", timeout_s=0.5)
    assert enters == []


@pytest.mark.parametrize("background_widget", [False, True])
def test_inject_user_message_via_tui_raises_when_paste_never_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    background_widget: bool,
) -> None:
    """A successful tmux paste command is not enough; the draft must render."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    sep = "─" * 60
    pane = f"draft message\n{sep}\n> \n{sep}"
    if background_widget:
        pane += f"\n  ● pytest running\n{sep}"
    pane += "\n? for shortcuts"
    enters: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Pane stays empty even after paste-buffer returns successfully."""
        del kwargs
        if cmd[-1] == "Enter":
            enters.append("Enter")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(AgyMessageNotSentError, match="did not render the pasted message"):
        inject_user_message_via_tui(bridge_dir, content="draft message", timeout_s=0.5)
    assert not enters


def test_paste_that_never_renders_while_agy_starts_a_turn_may_have_been_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """agy may have taken the paste as a submit, so a turn it started is not a message it lacks."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    captures_after_paste = {"n": 0}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Idle with no draft on the first look after the paste; running from then on."""
        if "capture-pane" in cmd and any("paste-buffer" in typed for typed in agy_pane.typed):
            captures_after_paste["n"] += 1
            if captures_after_paste["n"] > 1:
                agy_pane.screen = _AGY_RUNNING_PANE
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(RuntimeError, match="started a turn") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert not isinstance(raised.value, AgyMessageNotSentError)
    assert not [typed for typed in agy_pane.typed if typed[-1] in {"Enter", "M-m"}]


@pytest.mark.parametrize("wrapped_tail", [False, True])
def test_inject_user_message_via_tui_raises_when_turn_never_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    wrapped_tail: bool,
) -> None:
    """
    If no turn ever starts after the submit attempts, the delivery raises.

    The pasted draft stays visible forever (Enter never takes), so after the
    bounded re-send budget the executor gets a clear error rather than a false
    success.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    sep = "─" * 60
    footer = (
        f"\n{sep}\n  ● pytest running\n{sep}\n? for shortcuts"
        if wrapped_tail
        else "\n? for shortcuts"
    )
    content = (
        "Inspect these observations "
        + "compare temperature and humidity " * 12
        + "then summarize the final observations."
        if wrapped_tail
        else "draft message"
    )
    tui = {"pane": f"{sep}\n> {footer}"}
    enters: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Pane never leaves idle — the submit never starts a turn."""
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            draft = (
                "> then summarize the final\n  observations."
                if wrapped_tail
                else "> draft message"
            )
            tui["pane"] = f"{sep}\n{draft}{footer}"
        if cmd[-1] == "Enter":
            enters.append("Enter")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="draft is still visible") as raised:
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)
    # agy may still read an Enter it was sent; a resend stops at the draft left behind.
    assert not isinstance(raised.value, AgyMessageNotSentError)
    assert "check the Terminal before resending" in str(raised.value)
    assert enters


_AGY_TRUST_MENU_PANE = (
    "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"
)
# The menu framed by agy's rules, which gives it the shape of a prompt box.
_AGY_BOXED_TRUST_MENU_PANE = f"{'─' * 60}\n{_AGY_TRUST_MENU_PANE}{'─' * 60}\n"
_AGY_IDLE_COMPOSER_PANE = f"{'─' * 60}\n>\n{'─' * 60}\n? for shortcuts"
_AGY_DRAFT_PANE = f"{'─' * 60}\n> hi\n{'─' * 60}\n? for shortcuts"
_AGY_RUNNING_PANE = f"{'─' * 60}\n>\n{'─' * 60}\nesc to cancel"
# agy asking to approve a tool call, the menu an approval's keys answer.
_AGY_TOOL_APPROVAL_PANE = "Run `npm test`?\n> 1. Yes\n  2. Yes, and don't ask again\n  4. No\n"
_AGY_SOCKET = "/tmp/ex/tmux.sock"


class _FakeAgyPane:
    """
    tmux stand-in for one agy pane: serves ``screen`` and records keys typed into it.

    :param screen: Text ``capture-pane`` returns.
    :param workspace: ``pane_current_path`` tmux reports.
    :param pane_pid: ``pane_pid`` tmux reports; a relaunched agy gets a new one.
    :param reactions: Screen agy shows after a typed command containing the key, e.g.
        ``{"paste-buffer": _AGY_DRAFT_PANE}``.
    """

    def __init__(
        self,
        screen: str,
        *,
        workspace: str,
        pane_pid: str = "4242",
        reactions: dict[str, str] | None = None,
    ) -> None:
        self.screen = screen
        self.workspace = workspace
        self.pane_pid = pane_pid
        self.reactions = reactions or {}
        # How ``capture-pane`` fails, if it does: ``"exit_status"`` or ``"timeout"``.
        self.capture_fault: str | None = None
        self.typed: list[list[str]] = []
        # Window resizes and size options, which make agy redraw without typing into it.
        self.resized: list[list[str]] = []
        # The window's width and own ``window-size`` value tmux reports; empty when inherited.
        self.window_width = 80
        self.window_size = ""
        # A recorded command holding this argument takes effect, then times out, e.g. ``"-L"``.
        self.failing_arg: str | None = None

    def run(self, cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Answer tmux queries; record resizes and every other command, which would type."""
        del kwargs
        stdout = ""
        if "capture-pane" in cmd:
            if self.capture_fault == "timeout":
                raise subprocess.TimeoutExpired(cmd, 10.0)
            if self.capture_fault == "exit_status":
                return SimpleNamespace(returncode=1, stdout="", stderr="no server running")
            stdout = self.screen
        elif "show-options" in cmd:
            stdout = f"{self.window_width}\n{self.window_size}".strip() + "\n"
        elif "display-message" in cmd:
            stdout = f"{self.pane_pid}\t{self.workspace}\n"
        elif "has-session" not in cmd:
            resize = "resize-window" in cmd or "set-option" in cmd
            (self.resized if resize else self.typed).append(cmd)
            if "resize-window" in cmd:  # tmux pins a resized window's size
                self.window_size = "manual"
                self.window_width = int(cmd[-1]) if "-x" in cmd else self.window_width - 1
            elif "set-option" in cmd:
                self.window_size = cmd[-1] if "-w" in cmd else ""
            if self.failing_arg is not None and self.failing_arg in cmd:
                raise subprocess.TimeoutExpired(cmd, 10.0)
            for key, screen in self.reactions.items():
                if key in cmd:
                    self.screen = screen
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


@pytest.fixture
def agy_pane(monkeypatch: pytest.MonkeyPatch) -> _FakeAgyPane:
    """
    Route tmux through one fake agy pane showing an idle composer.

    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The pane; tests set its screen and workspace.
    """
    pane = _FakeAgyPane(_AGY_IDLE_COMPOSER_PANE, workspace="/work/repo")
    monkeypatch.setattr("subprocess.run", pane.run)
    return pane


def test_agy_trust_prompt_needs_the_menu_without_a_composer_footer() -> None:
    """The question alone can be transcript echo; the live menu replaces the footer."""
    assert _mod._agy_trust_prompt_shown(_AGY_TRUST_MENU_PANE)
    assert _mod._agy_trust_prompt_shown(
        "Do you trust the contents of\nthis project?\n> Yes, I trust this\nfolder"
    )
    assert not _mod._agy_trust_prompt_shown(_AGY_TRUST_MENU_PANE + "? for shortcuts")
    assert not _mod._agy_trust_prompt_shown("> hi\n? for shortcuts")


_QUOTED_FOOTERS = '_AGY_IDLE_MARKER = "? for shortcuts"\n_AGY_ACTIVE_MARKER = "esc to cancel"'


@pytest.mark.parametrize(
    ("pane", "shown"),
    [
        (f"{_QUOTED_FOOTERS}\n{_AGY_TRUST_MENU_PANE}  ↑/↓ Navigate · enter Confirm\n", True),
        (f"{_AGY_TRUST_MENU_PANE}{'─' * 60}\n>\n{'─' * 60}\n  Hindsight", False),
        (f"{_AGY_TRUST_MENU_PANE}{'─' * 60}\n>\n{'─' * 60}\nesc to cancel", False),
    ],
    ids=["menu-under-quoted-footers", "quoted-above-composer", "quoted-above-running-footer"],
)
def test_agy_trust_menu_is_read_from_the_bottom_of_the_screen(pane: str, shown: bool) -> None:
    """The live menu is the screen's bottom rows; the transcript can quote it or a footer."""
    assert _mod._agy_trust_prompt_shown(pane) is shown


@pytest.mark.parametrize(
    "menu_pane",
    [_AGY_BOXED_TRUST_MENU_PANE, "⣾  Generating...\n" + _AGY_BOXED_TRUST_MENU_PANE],
    ids=["boxed", "boxed-under-stale-activity-row"],
)
def test_agy_trust_menu_boxed_like_a_composer_is_still_the_menu(menu_pane: str) -> None:
    """Rules around the menu, or a leftover activity row above it, never make it a composer."""
    assert _mod._agy_trust_prompt_shown(menu_pane)
    assert not _mod._agy_composer_ready(menu_pane)


@pytest.mark.parametrize("menu_pane", [_AGY_TRUST_MENU_PANE, _AGY_BOXED_TRUST_MENU_PANE])
@pytest.mark.parametrize("timeout_s", [0.0, 5.0])
def test_inject_user_message_via_tui_stops_at_workspace_trust_menu(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    timeout_s: float,
    menu_pane: str,
) -> None:
    """
    agy's trust menu fails at once, naming the workspace, with nothing typed into it.

    A zero budget reaches the paste-time check; a positive one must not wait out
    the readiness budget on a screen that never draws a footer. The bridge notes the
    menu so the user's own answer can be recorded later.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = menu_pane
    started = time.monotonic()
    with pytest.raises(
        AgyMessageNotSentError, match="agy is asking whether to trust /work/repo"
    ) as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=timeout_s)
    assert time.monotonic() - started < 2.0
    assert "Yes, I trust this folder" in str(raised.value)
    assert agy_pane.typed == []
    launch_id = json.loads((bridge_dir / "tmux.json").read_text(encoding="utf-8"))["launch_id"]
    assert json.loads((bridge_dir / "trust_pending.json").read_text(encoding="utf-8")) == {
        "launch_id": launch_id,
        "pane_pid": "4242",
        "trusted_before": [],
        "workspace": "/work/repo",
    }


@pytest.mark.parametrize("fault", ["exit_status", "timeout"])
@pytest.mark.parametrize("delivery", ["message", "approval"])
def test_agy_pane_that_cannot_be_read_is_never_typed_into(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None, fault: str, delivery: str
) -> None:
    """A failed capture could hide agy's trust menu, so Omnigent types nothing at all."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _AGY_TRUST_MENU_PANE
    agy_pane.capture_fault = fault

    with pytest.raises(RuntimeError, match="could not read the agy terminal"):
        if delivery == "message":
            inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.05)
        else:
            send_interaction_keys_via_tui(bridge_dir, "1", "Enter")

    assert agy_pane.typed == []


@pytest.mark.parametrize(
    "screen",
    [
        f"{_QUOTED_FOOTERS}\n{_AGY_TOOL_APPROVAL_PANE}",
        f"{_AGY_TOOL_APPROVAL_PANE}esc to cancel",
        # Framed by agy's rules like an input box, but its cursor row is a numbered choice.
        f"{'─' * 60}\n{_AGY_TOOL_APPROVAL_PANE}{'─' * 60}\nesc to cancel",
        f"{_AGY_IDLE_COMPOSER_PANE}\n{_AGY_TOOL_APPROVAL_PANE}",
        "Run `npm test`?\n  1. Yes\n  2. Yes, and don't ask again\n> 4. No\nesc to cancel",
        # Drawn under an input box that is still on screen, so the menu has the keys.
        f"{'─' * 60}\n>\n{'─' * 60}\n{_AGY_TOOL_APPROVAL_PANE}esc to cancel",
        f"{'─' * 60}\n>\n{'─' * 60}\nAllow edit?\n  Yes\n  No\n  ↑/↓ Navigate · enter Confirm",
    ],
    ids=[
        "under-quoted-footers",
        "above-running-footer",
        "boxed",
        "below-old-composer",
        "last-option-above-running-footer",
        "under-the-input-box",
        "key-hints-under-the-input-box",
    ],
)
def test_inject_user_message_via_tui_types_nothing_without_agy_composer(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None, screen: str
) -> None:
    """Once readiness gives up, agy's tool-approval menu gets no paste, whatever surrounds it."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen

    with pytest.raises(RuntimeError, match="input box is not showing"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.05)

    assert agy_pane.typed == []


@pytest.mark.parametrize(
    "leftover",
    [
        f"{'─' * 60}\n> typed by hand\n{'─' * 60}\n? for shortcuts",
        f"{'─' * 60}\n> earlier message\n\n{'─' * 60}\n? for shortcuts",
        f"{'─' * 60}\n> [Pasted text #1 +17 lines]\n{'─' * 60}\n? for shortcuts",
        # An input box drawn without rules: the prompt row and the rows below it.
        "earlier answer\n> earlier message\n\n? for shortcuts",
        "earlier answer\n>\n  second row of an earlier draft\n? for shortcuts",
        # A tall draft scrolled its prompt row out of the box.
        f"{'─' * 60}\n  ↑ 3 more lines\n  fourth row of a tall draft\n{'─' * 60}\n? for shortcuts",
    ],
    ids=[
        "single-line",
        "text-above-the-cursor-row",
        "paste-placeholder",
        "unframed-prompt-row",
        "unframed-row-below-the-prompt",
        "prompt-row-scrolled-away",
    ],
)
def test_draft_left_in_agy_input_box_is_never_pasted_onto(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None, leftover: str
) -> None:
    """agy would record the draft and this message as one, and clearing keys can approve."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = leftover

    with pytest.raises(AgyMessageNotSentError, match="still holds an earlier draft"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert agy_pane.typed == []


@pytest.mark.parametrize(
    ("screen", "error"),
    [
        (
            f"{'─' * 60}\n  half-written draft\n{'─' * 60}\n? for shortcuts",
            "input box is not showing",
        ),
        (
            f"{'─' * 60}\n❯ half-written draft\n{'─' * 60}\n? for shortcuts",
            "input box is not showing",
        ),
        ("earlier answer\n\n? for shortcuts", "input box is off screen"),
    ],
    ids=[
        "draft-rows-without-a-glyph",
        "another-prompt-glyph",
        "footer-only",
    ],
)
def test_idle_footer_without_a_prompt_row_is_never_pasted_into(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    screen: str,
    error: str,
) -> None:
    """
    Without agy's prompt row the bridge cannot tell an empty box from a half-written draft.

    With no rule either, agy's screen is likely stale, so the error says how to redraw it.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen

    with pytest.raises(AgyMessageNotSentError, match=error):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert agy_pane.typed == []


# agy not redrawn after a resize: transcript rows run into the idle footer.
_AGY_STALE_PANE = (
    "● Updated the README and ran the tests.\n  All 12 tests passed.\n"
    f"  ? for shortcuts{' ' * 20}Gemini 4 Neon · high"
)


_UNSET_WINDOW_SIZE = ["set-option", "-wu", "-t", "main", "window-size"]


@pytest.mark.parametrize(
    ("redrawn", "window_size", "failing_arg", "restore"),
    [
        (True, "", None, _UNSET_WINDOW_SIZE),
        (False, "largest", None, ["set-option", "-w", "-t", "main", "window-size", "largest"]),
        # A failed widen still unpins the window, so an attached Terminal sizes it again.
        (True, "", "-x", _UNSET_WINDOW_SIZE),
        # tmux may apply a narrowing whose client timed out, so both are still put back.
        (False, "largest", "-L", ["set-option", "-w", "-t", "main", "window-size", "largest"]),
    ],
    ids=[
        "redrawn-by-the-resize",
        "still-stale-keeps-window-size",
        "failed-widen-still-unpins",
        "timed-out-narrowing-still-restores",
    ],
)
def test_stale_agy_screen_is_resized_to_redraw_before_typing(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    redrawn: bool,
    window_size: str,
    failing_arg: str | None,
    restore: list[str],
) -> None:
    """agy's window is resized, as resizing the Terminal would; keys go in once the box shows."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _AGY_STALE_PANE
    agy_pane.window_size = window_size
    agy_pane.failing_arg = failing_arg
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE, "Enter": _AGY_RUNNING_PANE}
    if redrawn:
        agy_pane.reactions["resize-window"] = _AGY_IDLE_COMPOSER_PANE
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)
        assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == ["Enter"]
    else:
        with pytest.raises(AgyMessageNotSentError, match="input box is off screen"):
            inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)
        assert agy_pane.typed == []
    # Narrowed a column and back, then the window's own size option is put back.
    assert [cmd[3:] for cmd in agy_pane.resized] == [
        ["resize-window", "-t", "main", "-L", "1"],
        ["resize-window", "-t", "main", "-x", "80"],
        restore,
    ]
    assert (agy_pane.window_width, agy_pane.window_size) == (80, window_size)


def test_draft_agy_is_still_redrawing_away_does_not_block_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """agy still draws a just-sent draft for a moment; once the box is empty, the paste goes in."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = f"{'─' * 60}\n> typed by hand\n{'─' * 60}\n? for shortcuts"
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE, "Enter": _AGY_RUNNING_PANE}
    reads = {"n": 0}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """The first two reads still show the draft; the third shows the empty box."""
        if "capture-pane" in cmd:
            reads["n"] += 1
            if reads["n"] == 3:
                agy_pane.screen = _AGY_IDLE_COMPOSER_PANE
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == ["Enter"]


@pytest.mark.parametrize(
    ("activity", "footer", "key"),
    [
        ("▸ earlier steer (alt+m to send immediately)", "esc to cancel", "M-m"),
        ("⎿  Sending to agent...", "esc to cancel", "M-m"),
        ("Thinking... (Enter/Esc to cancel)", "esc to cancel", "M-m"),
        (
            "▸ a queued message long enough that agy wraps it\n"
            "  onto a second row (alt+m to send immediately)",
            "esc to cancel",
            "M-m",
        ),
        # Queued messages wait in an idle box after a failed turn.
        ("▸ queued message", "? for shortcuts", "Enter"),
        ("Interrupted", "? for shortcuts", "Enter"),
    ],
    ids=[
        "queued-chip",
        "sending-to-agent",
        "thinking",
        "wrapped-queued-chip",
        "chip-without-hint",
        "interrupted",
    ],
)
def test_agy_activity_row_in_the_input_box_is_not_an_earlier_draft(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    activity: str,
    footer: str,
    key: str,
) -> None:
    """agy draws status rows above the prompt row inside the box; they hold no draft."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    rule = "─" * 60
    agy_pane.screen = f"{rule}\n{activity}\n>\n{rule}\n{footer}"
    agy_pane.reactions = {
        "paste-buffer": f"{rule}\n{activity}\n> hi\n{rule}\n{footer}",
        key: agy_pane.screen,
    }

    inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert agy_pane.typed[-1][-1] == key


def test_message_agy_queues_as_a_chip_above_the_prompt_was_taken(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None
) -> None:
    """A status line hides the running footer; agy shows the queued message above the prompt."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    rule = "─" * 60
    content = "do the thing please and report back when done"
    agy_pane.screen = f"{rule}\n>\n{rule}\n  Hindsight"
    agy_pane.reactions = {
        "paste-buffer": f"{rule}\n> {content}\n{rule}\n  Hindsight",
        "Enter": (
            f"{rule}\n▸ do the thing please and report back\n"
            f"  when done (alt+m to send immediately)\n>\n{rule}\n  Hindsight"
        ),
    }

    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == ["Enter"]


_DATABRICKS_TOKEN = "dapi" + "0123456789abcdef" * 2


@pytest.mark.parametrize(
    ("draft", "opening", "secrets"),
    [
        (f"> deploy with ghp_{'a' * 24}\n  then tell me", "deploy", ["ghp_", "aaaa"]),
        # agy wraps a long draft onto more rows, splitting a secret from its label or itself.
        ("> deploy it, the db password:\n  hunter2-prod-xyz then restart", "deploy", ["hunter2"]),
        (
            f"> deploy with ghp_{'a' * 12}\n  {'b' * 12} then go",
            "deploy",
            ["ghp_", "aaaa", "bbbb"],
        ),
        (f"> {_DATABRICKS_TOKEN} is the token", "[REDACTED]", ["dapi", "0123456789"]),
        # A token of a shape the patterns do not know, long enough to be one.
        ("> use Zq8Rk2vLx9TmW4pNs7Yb3Hc6 for now", "use", ["Zq8Rk2vL"]),
    ],
    ids=["one-row", "label-and-value-wrapped", "token-wrapped", "databricks-token", "long-run"],
)
def test_refused_draft_is_quoted_in_the_error_with_secrets_redacted(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    draft: str,
    opening: str,
    secrets: list[str],
) -> None:
    """The person needs to see which draft to clear, but never a secret it holds."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    rule = "─" * 60
    agy_pane.screen = f"{rule}\n{draft}\n{rule}\n? for shortcuts"

    with pytest.raises(AgyMessageNotSentError, match="still holds an earlier draft") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert f"It shows: {opening}" in str(raised.value)
    assert [secret for secret in secrets if secret in str(raised.value)] == []
    assert agy_pane.typed == []


def test_unreadable_pane_after_the_paste_says_the_draft_may_still_be_there(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """The screen is lost once the submit starts; the pasted draft is still in agy's input box."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Lose the screen at the submit's liveness check, after the paste rendered."""
        if "has-session" in cmd and any("paste-buffer" in typed for typed in agy_pane.typed):
            agy_pane.capture_fault = "exit_status"
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(AgyMessageNotSentError, match="after pasting the message") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert "after clearing" not in str(raised.value)
    assert "paste-buffer" in agy_pane.typed[-1]


def test_first_submit_key_that_is_never_typed_leaves_the_message_unsent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """A trust-menu note that cannot be dropped stops the first Enter before tmux types it."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE}
    submitting = {"started": False}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Mark the submit as started at its liveness check, after the paste."""
        if "has-session" in cmd and any("paste-buffer" in typed for typed in agy_pane.typed):
            submitting["started"] = True
        return agy_pane.run(cmd, **kwargs)

    def _drop_note(_bridge_dir: Path) -> None:
        if submitting["started"]:
            raise RuntimeError(f"could not clear the agy trust-menu note in {_bridge_dir}")

    monkeypatch.setattr("subprocess.run", _run)
    monkeypatch.setattr(_mod, "_drop_agy_trust_note", _drop_note)
    with pytest.raises(AgyMessageNotSentError, match="trust-menu note"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert not [typed for typed in agy_pane.typed if typed[-1] in {"Enter", "M-m"}]


def test_paste_file_that_cannot_be_written_leaves_the_message_unsent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """A full disk stops the paste before anything reaches agy's input box."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")

    def _no_space(*_args: object, **_kwargs: object) -> object:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_mod.tempfile, "NamedTemporaryFile", _no_space)
    with pytest.raises(AgyMessageNotSentError, match="No space left on device"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert agy_pane.typed == []


_AGY_RUNNING_DRAFT_PANE = f"{'─' * 60}\n> hi\n{'─' * 60}\nesc to cancel"


@pytest.mark.parametrize(
    ("screen", "draft", "key", "presses"),
    [
        (_AGY_IDLE_COMPOSER_PANE, _AGY_DRAFT_PANE, "Enter", 1),
        (_AGY_RUNNING_PANE, _AGY_RUNNING_DRAFT_PANE, "M-m", 1),
        # agy takes the last Enter, but the screen is lost before the bridge sees the box empty.
        (_AGY_IDLE_COMPOSER_PANE, _AGY_DRAFT_PANE, "Enter", 3),
    ],
    ids=["after-enter", "after-alt-m", "after-final-enter"],
)
def test_unreadable_pane_after_omnigent_typed_says_what_was_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    screen: str,
    draft: str,
    key: str,
    presses: int,
) -> None:
    """After a submit key the message may be sent, so the error must not invite a resend."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen
    agy_pane.reactions = {"paste-buffer": draft}
    pressed = {"n": 0}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Lose the pane's screen once *key* has been typed *presses* times."""
        result = agy_pane.run(cmd, **kwargs)
        if cmd[-1] == key:
            pressed["n"] += 1
            if pressed["n"] == presses:
                agy_pane.screen = _AGY_RUNNING_PANE
                agy_pane.capture_fault = "exit_status"
        return result

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(RuntimeError, match="check the Terminal before") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert "typed nothing" not in str(raised.value)
    assert not isinstance(raised.value, AgyMessageNotSentError)
    assert agy_pane.typed[-1][-1] == key
    assert pressed["n"] == presses


def test_trust_note_written_while_omnigent_types_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A menu noted while Omnigent's keys are in flight may be answered by those keys."""
    note = tmp_path / "trust_pending.json"
    monkeypatch.setattr(_mod, "_run_tmux", lambda *_args: note.write_text("{}"))

    _mod._type_into_agy(tmp_path, _AGY_SOCKET, "send-keys", "-t", "main", "Enter")

    assert not note.exists()


def test_trust_note_that_cannot_be_dropped_stops_typing(
    tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """If the note cannot be dropped, nothing is typed, so no keystroke can count as an answer."""
    (tmp_path / "trust_pending.json").mkdir()

    with pytest.raises(RuntimeError, match="trust-menu note"):
        _mod._type_into_agy(tmp_path, _AGY_SOCKET, "send-keys", "-t", "main", "Enter")

    assert agy_pane.typed == []


@pytest.mark.parametrize(
    ("screen", "error"),
    [
        (_AGY_TRUST_MENU_PANE, "agy is asking whether to trust /work/repo"),
        (_AGY_TOOL_APPROVAL_PANE, "input box is not showing"),
        (f"{_AGY_TOOL_APPROVAL_PANE}esc to cancel", "input box is not showing"),
    ],
    ids=["trust", "approval", "approval-running"],
)
def test_submit_stops_at_menu_shown_after_the_paste(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None, screen: str, error: str
) -> None:
    """A submit key on a menu could answer its highlighted choice."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen

    with pytest.raises(RuntimeError, match=error):
        _mod._submit_and_verify(bridge_dir, _AGY_SOCKET, "main", draft_seen=True)

    assert agy_pane.typed == []
    assert (bridge_dir / "trust_pending.json").exists() == (screen == _AGY_TRUST_MENU_PANE)


# A redraw frame whose only non-blank row is agy's right-aligned model footer.
_AGY_FOOTER_ONLY_PANE = "\n" * 20 + " " * 40 + "Gemini 4 Neon · high"


def _show_frames_once_submit_starts(
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    frames: list[str],
    *,
    on_frame: Callable[[], None] | None = None,
) -> None:
    """
    Show each of *frames* to one capture once the submit starts, after the paste.

    The last frame stays on screen until a typed key's reaction replaces it.
    """
    pending = list(frames)
    submitting = {"started": False}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        if "has-session" in cmd and any("paste-buffer" in typed for typed in agy_pane.typed):
            submitting["started"] = True
        if "capture-pane" in cmd and submitting["started"] and pending:
            agy_pane.screen = pending.pop(0)
            if on_frame is not None:
                on_frame()
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)


@pytest.mark.parametrize(
    "frames",
    [
        [_AGY_FOOTER_ONLY_PANE, _AGY_DRAFT_PANE],
        [_AGY_FOOTER_ONLY_PANE, _AGY_FOOTER_ONLY_PANE, _AGY_DRAFT_PANE],
        [_AGY_FOOTER_ONLY_PANE, _AGY_IDLE_COMPOSER_PANE, _AGY_DRAFT_PANE],
    ],
    ids=["one-blank-frame", "two-blank-frames", "box-back-before-its-draft"],
)
def test_submit_waits_out_a_blank_frame_after_a_seen_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    frames: list[str],
) -> None:
    """agy can redraw a blank screen just after showing the draft; the box comes back."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    # The frames end on the draft, so a long window costs nothing and cannot flake.
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 30.0)
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE, "Enter": _AGY_RUNNING_PANE}
    _show_frames_once_submit_starts(monkeypatch, agy_pane, frames)

    inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == ["Enter"]


@pytest.mark.parametrize(
    "after_blank",
    [_AGY_FOOTER_ONLY_PANE, _AGY_IDLE_COMPOSER_PANE],
    ids=["box-still-hidden", "box-back-before-its-draft"],
)
def test_slow_capture_of_a_blank_frame_still_leaves_re_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    after_blank: str,
) -> None:
    """A capture that stalls past the window still leaves re-reads for the box to come back."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 0.01)
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE, "Enter": _AGY_RUNNING_PANE}
    _show_frames_once_submit_starts(
        monkeypatch,
        agy_pane,
        [_AGY_FOOTER_ONLY_PANE, after_blank, _AGY_DRAFT_PANE],
        on_frame=lambda: time.sleep(0.05),
    )

    inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == ["Enter"]


@pytest.mark.parametrize(
    "interrupting_frame",
    [_AGY_TOOL_APPROVAL_PANE, _AGY_IDLE_COMPOSER_PANE],
    ids=["approval-menu", "box-without-the-draft"],
)
def test_recovered_draft_must_show_on_back_to_back_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    interrupting_frame: str,
) -> None:
    """Two draft reads with another frame between them are not a confirmed box."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    # Long enough that the frame between the drafts never lands past the deadline.
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 0.5)
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE}
    _show_frames_once_submit_starts(
        monkeypatch,
        agy_pane,
        [
            _AGY_FOOTER_ONLY_PANE,
            _AGY_DRAFT_PANE,
            interrupting_frame,
            _AGY_DRAFT_PANE,
            _AGY_TOOL_APPROVAL_PANE,
        ],
    )

    with pytest.raises(AgyMessageNotSentError) as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert str(raised.value).startswith(_mod._NO_INPUT_BOX_AFTER_PASTE)
    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


@pytest.mark.parametrize(
    ("frames", "error"),
    [
        ([_AGY_FOOTER_ONLY_PANE], AgyMessageNotSentError),
        ([_AGY_FOOTER_ONLY_PANE, _AGY_TOOL_APPROVAL_PANE], AgyMessageNotSentError),
        # The box comes back for one read before a menu finishes drawing over it.
        (
            [_AGY_FOOTER_ONLY_PANE, _AGY_DRAFT_PANE, _AGY_TOOL_APPROVAL_PANE],
            AgyMessageNotSentError,
        ),
        (
            [
                _AGY_FOOTER_ONLY_PANE,
                _AGY_RUNNING_DRAFT_PANE,
                f"{_AGY_TOOL_APPROVAL_PANE}esc to cancel",
            ],
            AgyMessageNotSentError,
        ),
        ([_AGY_FOOTER_ONLY_PANE, _AGY_IDLE_COMPOSER_PANE], _mod._AgyMessageMaybeSentError),
    ],
    ids=[
        "blank-past-the-window",
        "approval-menu-in-the-window",
        "approval-menu-after-the-box-came-back",
        "approval-menu-after-the-box-came-back-mid-turn",
        "box-back-without-the-draft",
    ],
)
def test_submit_key_is_held_back_when_the_box_does_not_return_with_the_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    frames: list[str],
    error: type[RuntimeError],
) -> None:
    """A screen without agy's box, or a box the draft left, never gets a submit key."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE}
    _show_frames_once_submit_starts(monkeypatch, agy_pane, frames)

    with pytest.raises(error) as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    if error is AgyMessageNotSentError:
        assert str(raised.value).startswith(_mod._NO_INPUT_BOX_AFTER_PASTE)
    else:
        assert "left agy's input box before Omnigent sent it" in str(raised.value)
    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


def test_stop_while_waiting_for_the_box_after_the_paste_sends_no_submit_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """A stop between re-reads ends the wait at once, leaving the draft unsent."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 30.0)
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE}
    stop = threading.Event()
    _show_frames_once_submit_starts(
        monkeypatch, agy_pane, [_AGY_FOOTER_ONLY_PANE], on_frame=stop.set
    )

    started = time.monotonic()
    with pytest.raises(_mod.AgyDeliveryStoppedError):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5, stop=stop)

    assert time.monotonic() - started < 5.0
    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


@pytest.mark.parametrize(
    ("draft_seen", "screen", "error"),
    [
        (False, _AGY_FOOTER_ONLY_PANE, "input box is not showing after the paste"),
        (True, _AGY_IDLE_COMPOSER_PANE, "left agy's input box before Omnigent sent it"),
    ],
    ids=["steer-whose-draft-never-showed", "draft-gone-without-a-blank-frame"],
)
def test_post_paste_check_reads_once_without_a_blank_frame_to_wait_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    draft_seen: bool,
    screen: str,
    error: str,
) -> None:
    """Only a seen draft whose box a frame hid is waited for; anything else fails at once."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    monkeypatch.setattr(_mod, "_DRAFT_RECHECK_TIMEOUT_S", 30.0)
    agy_pane.screen = screen
    captures: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        if "capture-pane" in cmd:
            captures.append(cmd)
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(RuntimeError, match=error):
        _mod._submit_and_verify(
            bridge_dir, _AGY_SOCKET, "main", needle="hi", draft_seen=draft_seen, pasted="hi"
        )

    assert len(captures) == 1
    assert agy_pane.typed == []


def test_inject_user_message_via_tui_rejects_empty_content(tmp_path: Path) -> None:
    """Empty content is a programming error, not something to type into the TUI."""
    with pytest.raises(RuntimeError, match="non-empty content"):
        inject_user_message_via_tui(tmp_path / "bridge", content="")


# ---------------------------------------------------------------------------
# Collapsed-paste draft detection
# ---------------------------------------------------------------------------


def test_draft_in_input_region_detects_collapsed_paste_placeholder() -> None:
    """
    agy's collapsed-paste placeholder counts as a rendered draft.

    Past ~13 line breaks agy replaces the pasted text with a single
    ``[Pasted text #N +M lines]`` row instead of echoing it, so the needle is
    never visible in the composer. Without this the render gate reads a
    correctly pasted multi-line prompt as "never rendered".
    """
    baseline = "> "
    pane = "> [Pasted text #1 +17 lines]\n? for shortcuts"
    assert _mod._draft_in_input_region(pane, "Find the current weather", baseline)
    # Once the placeholder leaves the composer the draft is gone (submit verified).
    submitted = "> \n? for shortcuts"
    assert not _mod._draft_in_input_region(submitted, "Find the current weather", baseline)


_LONG_PASTE_CONTENT = "\n".join(
    ["Find the current weather and inspect these observations"]
    + [f"Observation {index}: compare temperature and humidity" for index in range(16)]
    + ["Summarize the observations and finish the report"]
)
_LONG_PASTE_TAIL = _LONG_PASTE_CONTENT.splitlines()[-1]
_PASTE_COMPOSERS = {
    "ordinary": f"> {_LONG_PASTE_CONTENT.splitlines()[0]}",
    "collapsed": "  [Pasted text #1 +18 lines]",
    "scrolled": f"> ↑ 17 more lines\n  {_LONG_PASTE_TAIL}",
    "wrapped-tail": f"> {_LONG_PASTE_TAIL[:14]}\n  {_LONG_PASTE_TAIL[14:]}",
}


def _paste_pane(composer: str, *, background_widget: bool, footer: str = "? for shortcuts") -> str:
    """Render a composer below transcript history and above an optional task widget."""
    sep = "─" * 60
    pane = f"{sep}\n> previous prompt\n{sep}\n{composer}\n{sep}"
    if background_widget:
        pane += f"\n  ● pytest running\n{sep}"
    return pane + "\n" + footer


@pytest.mark.parametrize("draft_style", list(_PASTE_COMPOSERS))
@pytest.mark.parametrize("background_widget", [False, True])
def test_draft_in_input_region_detects_hidden_and_wrapped_pastes(
    draft_style: str, background_widget: bool
) -> None:
    """Layout variants recognize a changed draft and reject unchanged or cleared regions."""
    empty = _paste_pane("> ", background_widget=background_widget)
    baseline = _mod._agy_input_region(empty)
    rendered = _PASTE_COMPOSERS[draft_style]
    pane = _paste_pane(rendered, background_widget=background_widget)
    assert _mod._agy_input_region(pane) == rendered
    needles = _mod._submit_needles(_LONG_PASTE_CONTENT)
    extra_needles = tuple(needles[1:])
    assert _mod._draft_in_input_region(pane, needles[0], baseline, extra_needles)
    assert not _mod._draft_in_input_region(pane, needles[0], rendered, extra_needles)
    assert not _mod._draft_in_input_region(empty, needles[0], baseline, extra_needles)
    if draft_style == "wrapped-tail":
        assert not _mod._draft_in_input_region(pane, needles[0], baseline)
    elif draft_style == "ordinary":
        assert _mod._draft_in_input_region(pane, needles[0], baseline)


@pytest.mark.parametrize(("needle", "matches"), [("temperature", True), ("temperament", False)])
def test_needle_matches_candidates_across_a_mid_word_wrap(needle: str, matches: bool) -> None:
    assert _mod._needle_matches_candidates(needle, ["The tempe", "rature is stable"]) is matches


@pytest.mark.parametrize(
    ("draft_style", "background_widget"),
    [
        pytest.param("collapsed", True, id="collapsed-widget"),
        pytest.param("wrapped-tail", False, id="wrapped-tail"),
    ],
)
def test_inject_user_message_via_tui_submits_a_collapsed_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    draft_style: str,
    background_widget: bool,
) -> None:
    """Hidden or wrapped draft text submits once even above a background widget."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    rendered = _paste_pane(_PASTE_COMPOSERS[draft_style], background_widget=background_widget)
    submitted = _paste_pane("> ", background_widget=background_widget, footer="esc to cancel")
    tui = {"pane": _paste_pane("> ", background_widget=background_widget)}
    captures: list[str] = []
    enters = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy collapses the paste, then starts a turn on Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            captures.append(tui["pane"])
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = rendered
        if cmd[-1] == "Enter":
            assert rendered in captures, "observe the rendered draft before Enter"
            enters["n"] += 1
            tui["pane"] = submitted
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=_LONG_PASTE_CONTENT, timeout_s=0.5)

    assert enters["n"] == 1, "the rendered draft should submit on the first Enter"
    assert captures[-1] == submitted, "observe the consumed draft after Enter"


# ---------------------------------------------------------------------------
# Account-verification re-delivery
# ---------------------------------------------------------------------------


_VERIFYING_PANE = (
    "⚠ Verifying your account...\n"
    "  ⎿  We're finishing verifying your account eligibility.\n"
    "     This usually takes a moment. Please try again shortly.\n"
    "> \n? for shortcuts"
)


def test_inject_user_message_via_tui_redelivers_while_account_verifying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A turn agy answers with its account-verification notice is re-delivered.

    agy consumes a turn submitted before its startup eligibility check settles —
    the draft leaves the composer, so the submit verifies — and renders the
    notice instead of starting a cascade. Without a re-delivery the turn is lost
    and the terminal sits idle, which is what a programmatically dispatched
    sub-agent hits on every launch.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Reject the first submit with the notice; start a turn on the second."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE if pastes["n"] == 1 else "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 2, "expected the rejected turn to be re-delivered once"


@pytest.mark.parametrize(
    ("stop_at", "pastes_before_stop", "submits"),
    [
        ("before-paste", 0, 0),
        ("while-waiting-for-agy", 0, 0),
        ("during-empty-composer-wait", 0, 0),
        ("during-load-buffer", 0, 0),
        ("after-paste", 1, 0),
        ("during-liveness-probe-before-enter", 1, 0),
        ("after-rejected-submit", 1, 1),
        ("during-enter-retries", 1, 1),
        ("during-enter-retry-pane-probe", 1, 1),
        ("before-steer-fallback", 1, 1),
        ("during-steer-fallback-pane-probe", 1, 1),
    ],
)
def test_inject_user_message_via_tui_stops_before_submitting_a_stopped_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    stop_at: str,
    pastes_before_stop: int,
    submits: int,
) -> None:
    """
    A turn stopped during delivery is never submitted to agy, or re-delivered.

    No further submit key is typed after the stop: not a retried Enter, nor the Enter
    that queues a steer Alt+M left in place. After a paste the draft stays in agy's
    input box; no key is typed to clear it. A stop after a submit key reached agy says
    agy may hold the message.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    footer = (
        "esc to cancel"
        if stop_at in ("before-steer-fallback", "during-steer-fallback-pane-probe")
        else "? for shortcuts"
    )
    initial_pane = (
        "> old message\n? for shortcuts"
        if stop_at == "during-empty-composer-wait"
        else f"> \n{footer}"
    )
    tui = {"pane": "Loading..." if stop_at == "while-waiting-for-agy" else initial_pane}
    stop = threading.Event()
    typed: list[list[str]] = []
    probes_after_paste: list[list[str]] = []
    pane_reads = 0
    if stop_at == "during-steer-fallback-pane-probe":
        monkeypatch.setattr(_mod, "_STEER_VERIFY_TIMEOUT_S", 0.0)
    if stop_at == "during-enter-retry-pane-probe":
        monkeypatch.setattr(_mod, "_SUBMIT_VERIFY_TIMEOUT_S", 0.0)
    if stop_at == "before-paste":
        stop.set()

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy answers the first submit with its account-verification notice."""
        nonlocal pane_reads
        del kwargs
        if "has-session" in cmd:
            if any("paste-buffer" in typed_cmd for typed_cmd in typed):
                probes_after_paste.append(cmd)
            # The second liveness probe after the paste is the last one before Enter.
            if stop_at == "during-liveness-probe-before-enter" and len(probes_after_paste) == 2:
                stop.set()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            pane_reads += 1
            stop_during_capture = (
                stop_at == "while-waiting-for-agy"
                or (stop_at == "during-empty-composer-wait" and pane_reads == 2)
                or (
                    stop_at == "during-steer-fallback-pane-probe"
                    and any(typed_cmd[-1] == _mod._AGY_STEER_KEY for typed_cmd in typed)
                )
                or (
                    stop_at == "during-enter-retry-pane-probe"
                    and any(typed_cmd[-1] == "Enter" for typed_cmd in typed)
                )
            )
            if stop_during_capture:
                stop.set()
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        typed.append(cmd)
        if "load-buffer" in cmd and stop_at == "during-load-buffer":
            stop.set()
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n{footer}"
            if stop_at == "after-paste":
                stop.set()
        if cmd[-1] in ("Enter", _mod._AGY_STEER_KEY):
            # The draft stays in the composer when agy folds the key into the paste.
            if stop_at not in (
                "during-enter-retries",
                "during-enter-retry-pane-probe",
                "before-steer-fallback",
                "during-steer-fallback-pane-probe",
            ):
                tui["pane"] = _VERIFYING_PANE
            if stop_at not in (
                "after-paste",
                "during-enter-retry-pane-probe",
                "during-steer-fallback-pane-probe",
            ):
                stop.set()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    stopped = _mod.AgyDeliveryStoppedAfterSubmitError if submits else _mod.AgyDeliveryStoppedError
    began = time.monotonic()
    with pytest.raises(stopped) as raised:
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=10.0, stop=stop)

    # A stop after the paste was typed, before any submit, leaves it in agy's input box.
    left_in_box = pastes_before_stop > 0 and not submits
    assert isinstance(raised.value, _mod.AgyDeliveryStoppedWithDraftError) is left_in_box

    # A stop while agy's input box is not up yet ends the wait for it at once.
    assert time.monotonic() - began < 5.0
    assert sum("paste-buffer" in cmd for cmd in typed) == pastes_before_stop
    assert len([cmd for cmd in typed if cmd[-1] in ("Enter", _mod._AGY_STEER_KEY)]) == submits
    if stop_at in (
        "before-paste",
        "while-waiting-for-agy",
        "during-empty-composer-wait",
        "during-load-buffer",
    ):
        assert not any(
            "paste-buffer" in cmd or cmd[-1] in ("Enter", _mod._AGY_STEER_KEY) for cmd in typed
        )


def test_inject_user_message_via_tui_stops_waiting_for_a_terminal_agy_has_not_advertised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A stopped first turn gives up at once while agy's terminal is still starting.

    Its delivery holds the lock that types into agy, so waiting out the readiness
    budget would hold up the next message.
    """
    monkeypatch.setattr(_mod, "_TMUX_POLL_INTERVAL_S", 0.01)
    stop = threading.Event()
    stop.set()
    began = time.monotonic()
    with pytest.raises(_mod.AgyDeliveryStoppedError):
        inject_user_message_via_tui(
            tmp_path / "bridge", content="do the thing", timeout_s=3.0, stop=stop
        )
    assert time.monotonic() - began < 1.0


def test_inject_user_message_via_tui_raises_when_account_verification_never_clears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    Re-delivery is bounded: a never-clearing notice surfaces a clear error.

    Retrying forever would hang the turn; the executor needs a failure it can
    surface so the user learns the account is not usable yet.
    """
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Every submit is answered with the verification notice."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="still verifying the Antigravity account"):
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)


def test_redelivery_stopped_before_its_submit_may_still_have_reached_agy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """agy already took the first submit while verifying, so the message is not known unsent."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    attempts: list[str] = []

    def _paste_and_submit(*_args: object, **_kwargs: object) -> None:
        attempts.append("paste")
        if len(attempts) > 1:
            raise AgyMessageNotSentError("agy's input box is not showing")

    monkeypatch.setattr(_mod, "_paste_and_submit", _paste_and_submit)
    monkeypatch.setattr(_mod, "_account_verification_rejected", lambda *_args: True)

    with pytest.raises(RuntimeError, match="input box is not showing") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert attempts == ["paste", "paste"]
    assert not isinstance(raised.value, AgyMessageNotSentError)


_RULE = "─" * 60
_IDLE = f"{_RULE}\n>\n{_RULE}\n? for shortcuts"
_IDLE_DRAFT = f"{_RULE}\n> do the thing\n{_RULE}\n? for shortcuts"
_RUNNING = f"{_RULE}\n>\n{_RULE}\nesc to cancel"
_RUNNING_DRAFT = f"{_RULE}\n> do the thing\n{_RULE}\nesc to cancel"


@pytest.mark.parametrize(
    ("start", "script"),
    [
        (_IDLE, [("paste-buffer", _IDLE_DRAFT), ("Enter", _RUNNING)]),
        (_RUNNING, [("paste-buffer", _RUNNING_DRAFT), ("M-m", _RUNNING)]),
        (_IDLE, [("paste-buffer", _IDLE_DRAFT), ("Enter", _IDLE_DRAFT), ("Enter", _RUNNING)]),
        (
            _IDLE,
            [
                ("paste-buffer", _IDLE_DRAFT),
                ("Enter", _VERIFYING_PANE),
                ("paste-buffer", _IDLE_DRAFT),
                ("Enter", _RUNNING),
            ],
        ),
        (_IDLE_DRAFT, []),
    ],
    ids=["first-turn", "mid-turn-steer", "enter-resent", "verification-redelivery", "draft-left"],
)
def test_delivery_types_only_the_paste_and_its_submit_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    start: str,
    script: list[tuple[str, str]],
) -> None:
    """
    Every other key is bound to something in agy, e.g. Ctrl+K to approving a sub-agent's step.

    Menu answers go through :func:`send_interaction_keys_via_tui`, only once agy's RPC reports
    the menu, so they are not message delivery.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = start
    steps = list(script)

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Move agy's screen to the next scripted state as its key is typed."""
        result = agy_pane.run(cmd, **kwargs)
        if steps and steps[0][0] in cmd:
            agy_pane.screen = steps.pop(0)[1]
        return result

    monkeypatch.setattr("subprocess.run", _run)
    if script:
        inject_user_message_via_tui(bridge_dir, content="do the thing", timeout_s=0.5)
    else:
        with pytest.raises(AgyMessageNotSentError, match="still holds an earlier draft"):
            inject_user_message_via_tui(bridge_dir, content="do the thing", timeout_s=0.5)

    assert steps == []
    tmux = ["tmux", "-S", _AGY_SOCKET]
    for typed in agy_pane.typed:
        assert typed[:3] == tmux
        assert typed[3] in {"load-buffer", "paste-buffer", "send-keys"}, typed
        if typed[3] == "send-keys":
            assert typed[4:] in (["-t", "main", "Enter"], ["-t", "main", "M-m"]), typed


_TOOL_MENU = "Run `rm -rf build`?\n> 1. Yes\n  2. Yes, and don't ask again\n  3. No\n"


@pytest.mark.parametrize(
    ("start", "pasted", "menu", "menu_after", "submit_keys"),
    [
        (_RUNNING, _RUNNING, _TOOL_MENU, "paste-buffer", []),
        (_IDLE, _IDLE_DRAFT, _TOOL_MENU, "paste-buffer", []),
        (_RUNNING, _RUNNING_DRAFT, f"{_TOOL_MENU}esc to cancel", "paste-buffer", []),
        (_RUNNING, _RUNNING_DRAFT, f"{_TOOL_MENU}esc to cancel", "M-m", ["M-m"]),
        (_IDLE, _IDLE_DRAFT, _TOOL_MENU, "Enter", ["Enter"]),
        # The menu drawn under agy's input box, which still shows the draft.
        (
            _IDLE,
            _IDLE_DRAFT,
            f"{_RULE}\n> do the thing\n{_RULE}\n{_TOOL_MENU}",
            "paste-buffer",
            [],
        ),
        (
            _RUNNING,
            _RUNNING_DRAFT,
            f"{_RULE}\n> do the thing\n{_RULE}\n{_TOOL_MENU}esc to cancel",
            "M-m",
            ["M-m"],
        ),
    ],
    ids=[
        "steer-never-shown",
        "after-paste",
        "over-running-footer",
        "before-enter-after-alt-m",
        "before-resent-enter",
        "under-the-box-after-paste",
        "under-the-box-before-enter-after-alt-m",
    ],
)
def test_submit_key_is_never_typed_into_a_menu_shown_after_the_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    start: str,
    pasted: str,
    menu: str,
    menu_after: str,
    submit_keys: list[str],
) -> None:
    """A tool-approval menu in place of agy's input box would take Enter as its "1. Yes"."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    # agy has not taken a submit key yet when the bridge next looks.
    monkeypatch.setattr(_mod, "_SUBMIT_VERIFY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(_mod, "_STEER_VERIFY_TIMEOUT_S", 0.0)
    agy_pane.screen = start
    agy_pane.reactions = {"paste-buffer": pasted}
    if menu_after != "paste-buffer":
        agy_pane.reactions[menu_after] = menu

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Show the menu once the submit starts, after the paste."""
        if (
            menu_after == "paste-buffer"
            and "has-session" in cmd
            and any("paste-buffer" in typed for typed in agy_pane.typed)
        ):
            agy_pane.screen = menu
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(RuntimeError, match="input box is not showing") as raised:
        inject_user_message_via_tui(bridge_dir, content="do the thing", timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == submit_keys
    assert isinstance(raised.value, AgyMessageNotSentError) == (not submit_keys)


_THINKING_ROW = "Thinking... (Enter/Esc to cancel)"
_WRAPPED_CHIP = (
    "▸ a queued message long enough that agy wraps it\n"
    "  onto a second row (alt+m to send immediately)"
)


@pytest.mark.parametrize(
    ("content", "start", "drawn", "key"),
    [
        (
            "1. run the tests\n2. fix lint",
            _IDLE,
            f"{_RULE}\n> 1. run the tests\n  2. fix lint\n{_RULE}\n? for shortcuts",
            "Enter",
        ),
        ("2. sounds good", _IDLE, f"{_RULE}\n> 2. sounds good\n{_RULE}\n? for shortcuts", "Enter"),
        # Rows shaped like an approval's "> 1. Yes" and "2. No" choices.
        (
            "1. Yes, do it\n2. No tests",
            _IDLE,
            f"{_RULE}\n> 1. Yes, do it\n  2. No tests\n{_RULE}\n? for shortcuts",
            "Enter",
        ),
        # A steer under agy's status row, so the numbered row is not the box's first row.
        (
            "1. also check lint",
            f"{_RULE}\n{_THINKING_ROW}\n>\n{_RULE}\nesc to cancel",
            f"{_RULE}\n{_THINKING_ROW}\n> 1. also check lint\n{_RULE}\nesc to cancel",
            "M-m",
        ),
        # agy's rows left above the prompt after a cancelled or failed turn.
        (
            "1. run the tests",
            f"{_RULE}\nInterrupted\n>\n{_RULE}\n? for shortcuts",
            f"{_RULE}\nInterrupted\n> 1. run the tests\n{_RULE}\n? for shortcuts",
            "Enter",
        ),
        (
            "1. run the tests",
            f"{_RULE}\n▸ queued message\n>\n{_RULE}\n? for shortcuts",
            f"{_RULE}\n▸ queued message\n> 1. run the tests\n{_RULE}\n? for shortcuts",
            "Enter",
        ),
        (
            "1. also check lint",
            f"{_RULE}\n{_WRAPPED_CHIP}\n>\n{_RULE}\nesc to cancel",
            f"{_RULE}\n{_WRAPPED_CHIP}\n> 1. also check lint\n{_RULE}\nesc to cancel",
            "M-m",
        ),
        # agy's input box drawn without rules.
        ("1. run the tests", ">\n? for shortcuts", "> 1. run the tests\n? for shortcuts", "Enter"),
        (
            "1. also check lint",
            "> earlier prompt\n\n>\nesc to cancel",
            "> earlier prompt\n\n> 1. also check lint\nesc to cancel",
            "M-m",
        ),
        (
            "1. run the tests and then report every failure",
            ">\n? for shortcuts",
            "> 1. run the tests and then\n  report every failure\n? for shortcuts",
            "Enter",
        ),
    ],
    ids=[
        "numbered-list",
        "numbered-reply",
        "numbered-yes-and-no",
        "numbered-steer-under-a-status-row",
        "numbered-under-interrupted",
        "numbered-under-chip-without-hint",
        "numbered-steer-under-wrapped-chip",
        "numbered-unframed",
        "numbered-steer-unframed",
        "numbered-unframed-wrapped",
    ],
)
def test_message_starting_with_a_number_is_delivered(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    content: str,
    start: str,
    drawn: str,
    key: str,
) -> None:
    """agy's prompt row then reads ``> 1. run the tests``, shaped like a menu's cursor row."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = start
    agy_pane.reactions = {"paste-buffer": drawn, key: start if key == "M-m" else _RUNNING}

    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert [typed[-1] for typed in agy_pane.typed if "send-keys" in typed] == [key]
    assert all(
        typed[3] in {"load-buffer", "paste-buffer", "send-keys"} for typed in agy_pane.typed
    )


@pytest.mark.parametrize(
    ("content", "menu"),
    [
        ("1. Yes", "Run `echo ok`?\n> 1. Yes\n  2. No\n? for shortcuts"),
        ("1. Allow once", "> 1. Allow once\n  2. Always allow\nesc to cancel"),
        ("1. Allow once", "> 1. Allow once\n  ↑/↓ Navigate · enter Confirm\n? for shortcuts"),
    ],
    ids=["approval-over-idle-footer", "other-choice-over-running-footer", "key-hints"],
)
def test_unframed_menu_whose_cursor_shows_the_pasted_line_gets_no_submit_key(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    content: str,
    menu: str,
) -> None:
    """Without rules, a numbered row is agy's prompt only with the footer right under it."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = ">\n? for shortcuts"
    agy_pane.reactions = {"paste-buffer": menu}

    with pytest.raises(RuntimeError, match="input box is not showing"):
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


def test_boxed_menu_that_replaces_the_pasted_draft_gets_no_submit_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """A numbered row opening agy's box reads as its prompt, so Enter also needs the draft."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _IDLE
    agy_pane.reactions = {"paste-buffer": _IDLE_DRAFT}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Draw a boxed menu in place of the draft once the submit starts."""
        if "has-session" in cmd and any("paste-buffer" in typed for typed in agy_pane.typed):
            # Not a Yes/No approval, which agy's composer check already refuses.
            agy_pane.screen = (
                f"{_RULE}\n> 1. Allow once\n  2. Always allow\n{_RULE}\nesc to cancel"
            )
        return agy_pane.run(cmd, **kwargs)

    monkeypatch.setattr("subprocess.run", _run)
    with pytest.raises(RuntimeError, match="left agy's input box") as raised:
        inject_user_message_via_tui(bridge_dir, content="do the thing", timeout_s=0.5)

    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]
    assert not isinstance(raised.value, AgyMessageNotSentError)


def test_matching_draft_on_unframed_approval_menu_is_not_submitted(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
) -> None:
    """A menu replacing a matching draft gets no Enter or Alt+M."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _IDLE
    agy_pane.reactions = {"paste-buffer": "Run `echo ok`?\n> 1. Yes\n  2. No\n"}

    with pytest.raises(RuntimeError, match="input box is not showing"):
        inject_user_message_via_tui(bridge_dir, content="1. Yes", timeout_s=0.5)

    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


@pytest.mark.parametrize(
    ("content", "start", "reactions"),
    [
        (
            "do the thing",
            f"{_RULE}\nRun `echo ok`?\n> 1. Yes\n  2. No\n{_RULE}\n? for shortcuts",
            {},
        ),
        (
            "1. Yes",
            _IDLE,
            {
                "paste-buffer": (
                    f"{_RULE}\nRun `echo ok`?\n> 1. Yes\n  2. No\n{_RULE}\n? for shortcuts"
                )
            },
        ),
    ],
    ids=["without-matching-draft", "matching-pasted-draft"],
)
def test_title_row_before_numbered_menu_is_not_the_composer(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    content: str,
    start: str,
    reactions: dict[str, str],
) -> None:
    """A ruled menu title and matching cursor never become an input box."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = start
    agy_pane.reactions = reactions

    with pytest.raises(RuntimeError, match=r"input box is not showing|menu"):
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert not [typed for typed in agy_pane.typed if "send-keys" in typed]


def test_leftover_draft_starting_with_a_number_is_quoted_as_an_earlier_draft(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None
) -> None:
    """The person must be told which draft to clear, not that agy's input box is missing."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = f"{_RULE}\n> 1. run the tests\n  2. fix lint\n{_RULE}\n? for shortcuts"

    with pytest.raises(_mod.AgyExistingDraftError, match="still holds an earlier draft") as raised:
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert "open the Terminal and clear it (or press Enter there to send it)" in str(raised.value)
    assert "It shows: 1. run the tests…" in str(raised.value)
    assert agy_pane.typed == []


def test_inject_user_message_via_tui_does_not_redeliver_an_accepted_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A stale notice left on screen from a prior attempt never causes a duplicate.

    agy clears the notice only when a turn actually starts, so the running-turn
    marker must win over notice text still visible in the same capture.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Start a turn while the previous attempt's notice is still rendered."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE.replace("? for shortcuts", "esc to cancel")
        return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 1, "a running turn must not be re-delivered"


def test_inject_user_message_via_tui_ignores_stale_notice_with_changed_active_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A renamed active footer still prevents a stale-notice duplicate."""
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 0.2)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Reject once, then accept while the stale notice remains visible."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = (
                _VERIFYING_PANE
                if pastes["n"] == 1
                else _VERIFYING_PANE.replace(
                    "? for shortcuts", "(generating response, press the cancel key to stop)"
                )
            )
        return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 2, "the accepted retry must not be delivered again"


# ---------------------------------------------------------------------------
# Composer-region detection robustness (#1598 review follow-ups)
# ---------------------------------------------------------------------------


def test_agy_separator_line_accepts_pure_and_decorated_rules() -> None:
    """Separator detection accepts a pure ─ rule and corner/join-decorated rules.

    agy 1.0.14 renders a pure ``─`` composer rule, but a future build could frame
    it with box-drawing corners; detection must tolerate that without matching
    ordinary text or a short dash run.
    """
    assert _mod._agy_separator_line("─" * 60)
    assert _mod._agy_separator_line("╭" + "─" * 40 + "╮")
    assert _mod._agy_separator_line("├" + "─" * 20 + "┤")
    # Not separators: ordinary text, ASCII dashes, and < 8 rule chars.
    assert not _mod._agy_separator_line("> Generating the answer now")
    assert not _mod._agy_separator_line("--- short ---")
    assert not _mod._agy_separator_line("─────")


def test_draft_candidate_lines_keep_prompt_text_with_status_words() -> None:
    """A draft line carrying the ``>`` prompt is kept even if it contains a status word.

    The chrome filters (``Generating``/idle/active markers) must apply only to
    non-prompt rows; otherwise a legitimate message whose first line contains such
    a word is filtered out and the turn is misread as "never rendered".
    """
    region = "> Generating a fix for the esc to cancel bug\n? for shortcuts"
    candidates = _mod._agy_draft_candidate_lines(region)
    assert "Generating a fix for the esc to cancel bug" in candidates
    # The non-prompt idle footer row is still filtered.
    assert "? for shortcuts" not in candidates


@pytest.mark.parametrize(
    "chat_line",
    [
        "  The build kept Generating... output for a while",
        "Generating the migration is slow, please fix it",
        "> Generating... a reply",
        "> 1. Yes, please continue",
        "● Running command output was empty",
    ],
)
def test_agy_turn_running_ignores_chat_text_mentioning_activity(chat_line: str) -> None:
    """Chat text that merely mentions an activity word is not a running turn.

    Activity rows count only at the start of a line, after an optional spinner
    glyph and never on a ``>`` prompt line, so an idle composer still gets Enter.
    """
    sep = "─" * 60
    pane = f"{chat_line}\n{sep}\n>\n{sep}\n  Hindsight"
    assert not _mod._agy_turn_running(pane)
    assert _mod._agy_composer_ready(pane)


@pytest.mark.parametrize(
    ("rows_above_composer", "footer"),
    [
        ("  • Generating...", "? for shortcuts"),
        ("  │ Generating...", "? for shortcuts"),
        ("      Generating...", "? for shortcuts"),
        ("⣽ Running command... 3s", "? for shortcuts"),
        ("• Running command... npm test", "  Hindsight"),
        ("│ Sending to agent...", "  Hindsight"),
        ("Generating...\n  wrote _site/index.html", "  Hindsight"),
        ("⣽ Running command... 3s\nDone.\nAll 12 tests passed.\nSee the log.", "  Hindsight"),
    ],
    ids=[
        "bullet-generating-idle",
        "gutter-generating-idle",
        "indented-generating-idle",
        "spinner-row-idle",
        "bullet-running-command",
        "gutter-sending-to-agent",
        "generating-not-directly-above",
        "spinner-row-far-above",
    ],
)
def test_agy_turn_running_ignores_stale_activity_rows(
    rows_above_composer: str, footer: str
) -> None:
    """Leftover activity text is not a running turn.

    The idle footer always wins. Without it, only agy's own row shapes just above
    the prompt box count, so idle turns still get a verified Enter.
    """
    sep = "─" * 60
    pane = f"{rows_above_composer}\n{sep}\n>\n{sep}\n{footer}"
    assert not _mod._agy_turn_running(pane)


@pytest.mark.parametrize(
    "activity_row",
    [
        "⣽ Running command... 3s",
        "Generating...",
        "  ⎿  Sending to agent...",
        "✻ Generating...",
        "◐ Running command... 3s",
    ],
)
def test_agy_turn_running_reads_agy_activity_rows_above_the_composer(activity_row: str) -> None:
    """agy's activity row right above the composer shows a turn whose footer is hidden."""
    sep = "─" * 60
    pane = f"> fix the tests\n{activity_row}\n{sep}\n>\n{sep}\n  Hindsight"
    assert _mod._agy_turn_running(pane)


@pytest.mark.parametrize("activity_row", ["⣽ Running command... 3s", "Generating..."])
def test_agy_turn_running_reads_agy_activity_row_below_the_composer(activity_row: str) -> None:
    """Rows under the composer are never transcript, so an activity row there counts."""
    sep = "─" * 60
    pane = f"> fix the tests\n{sep}\n>\n{sep}\n{activity_row}\n  Hindsight"
    assert _mod._agy_turn_running(pane)


@pytest.mark.parametrize(
    ("transcript", "composer", "footer", "running"),
    [
        ('_AGY_IDLE_MARKER = "? for shortcuts"', ">", "esc to cancel", True),
        ('_AGY_IDLE_MARKER = "? for shortcuts"', ">", "Press up to edit queued messages", True),
        ('_AGY_ACTIVE_MARKER = "esc to cancel"', ">", "? for shortcuts", False),
        ("> fix the tests", "> say esc to cancel stops it", "? for shortcuts", False),
    ],
    ids=["idle-text-running-footer", "idle-text-queued-footer", "running-text", "running-draft"],
)
def test_agy_turn_running_reads_only_the_footer_under_the_composer(
    transcript: str, composer: str, footer: str, running: bool
) -> None:
    """Footer words in the transcript (agy reading this bridge) or a draft never decide."""
    sep = "─" * 60
    pane = f"{transcript}\n{sep}\n{composer}\n{sep}\n{footer}"
    assert _mod._agy_turn_running(pane) is running


def test_draft_in_input_region_keeps_prompt_text_with_status_words() -> None:
    """A draft whose first line contains 'Generating' is detected, not hard-failed."""
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    content = "Generating the migration is slow, please fix it"
    needle = _mod._submit_needle(content)
    pane = f"{sep}\n> {content}\n{sep}\n? for shortcuts"
    assert _mod._draft_in_input_region(pane, needle, baseline)


def test_draft_in_input_region_matches_short_message_by_composer_change() -> None:
    """An empty needle (short message) is detected by a changed composer, not text.

    A draft in a composer that differs from the pre-paste baseline counts as
    present; the unchanged baseline (or a fresh empty composer after submit) does
    not — so short messages are render/submit-verified instead of submitted blind.
    """
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    pane_with_draft = f"{sep}\n> ok\n{sep}\n? for shortcuts"
    pane_after_submit = f"{sep}\n> ok\n{sep}\n>\n{sep}\nesc to cancel"
    assert _mod._draft_in_input_region(pane_with_draft, "", baseline)
    assert not _mod._draft_in_input_region(pane_after_submit, "", baseline)


def test_format_pane_debug_tail_redacts_email_and_secrets() -> None:
    """The diagnostic pane tail redacts emails and common secret shapes (#1598)."""
    pane = (
        "signed in as alice@example.com\n"
        "key sk-ABCDEF0123456789ABCDEF\n"
        "export GH=ghp_ABCDEFGHIJ0123456789ABCDEFGHIJ\n"
        "Authorization: Bearer abcdef123456\n"
        f"DATABRICKS_HOST_TOKEN {_DATABRICKS_TOKEN}\n"
        "> draft text"
    )
    out = _mod._format_pane_debug_tail(pane)
    assert _DATABRICKS_TOKEN[:12] not in out
    assert "alice@example.com" not in out
    assert "sk-ABCDEF0123456789ABCDEF" not in out
    assert "ghp_ABCDEFGHIJ0123456789ABCDEFGHIJ" not in out
    assert "[REDACTED_EMAIL]" in out
    assert "[REDACTED_SECRET]" in out
    assert "> draft text" in out  # non-secret context is preserved
    assert _mod._format_pane_debug_tail("") == "<empty pane>"


def test_inject_user_message_via_tui_delivers_short_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A short message with no stable needle ('ok') is render- and submit-verified.

    The empty-needle path must not submit blind: the draft is confirmed to render
    by composer change, and submission is confirmed by the draft clearing — so a
    legitimate short turn is delivered with exactly one verified Enter.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    enters = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Idle, draft after paste, composer clears after Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> ok\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            tui["pane"] = "> \n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="ok", timeout_s=0.5)
    assert enters["n"] == 1


def test_inject_user_message_via_tui_short_message_raises_when_not_submitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A short message whose draft never clears fails loudly, not silently.

    Regression guard for the empty-needle path: previously a no-needle message was
    submitted with a single unverified Enter, so a folded Enter left it stuck in
    the composer and the turn was silently lost. It must now raise.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Draft renders but never clears (Enter folded into the paste burst)."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> ok\n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="draft is still visible"):
        inject_user_message_via_tui(bridge_dir, content="ok", timeout_s=0.5)


# ---------------------------------------------------------------------------
# Omnigent MCP relay wiring (sys_* tools) — #1194
# ---------------------------------------------------------------------------


def test_write_agent_instructions_refreshes_only_the_owned_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Always-on startup text is private and coexists with the user's rules."""
    bridge_dir = tmp_path / "bridge"
    rules_dir = agy_gemini_dir(bridge_dir) / "config" / "rules"
    rules_dir.mkdir(parents=True)
    user_rule = rules_dir / "user-rule.md"
    user_rule.write_text("Keep the user's rule.", encoding="utf-8")
    instructions = "  Authored instructions.  \n\nFramework guidance."

    path = write_agent_instructions(bridge_dir, instructions)

    assert path == rules_dir / "omnigent_instructions.md"
    assert path.read_text(encoding="utf-8") == (
        "---\ntrigger: always_on\n---\n\n" + instructions + "\n"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert write_agent_instructions(bridge_dir, "Updated on resume.") == path
    assert "Updated on resume." in path.read_text(encoding="utf-8")
    assert "Authored instructions." not in path.read_text(encoding="utf-8")
    previous = path.read_bytes()

    def fail_replace(*_args: object) -> None:
        raise PermissionError("read-only startup rule")

    with monkeypatch.context() as patch:
        patch.setattr("omnigent.harnesses.antigravity_native.bridge.os.replace", fail_replace)
        with pytest.raises(PermissionError, match="read-only startup rule"):
            write_agent_instructions(bridge_dir, "Replacement must not be visible.")
    assert path.read_bytes() == previous
    assert {entry.name for entry in rules_dir.iterdir()} == {path.name, user_rule.name}
    assert write_agent_instructions(bridge_dir, None) is None
    assert not path.exists()
    assert user_rule.read_text(encoding="utf-8") == "Keep the user's rule."


@pytest.mark.parametrize("linked_dir", ["gemini", "rules", "cyclic-rules"])
def test_write_agent_instructions_never_follows_rules_outside_the_bridge(
    tmp_path: Path, linked_dir: str
) -> None:
    """A linked user configuration must not receive a generated startup rule."""
    bridge_dir = tmp_path / "bridge"
    gemini_dir = agy_gemini_dir(bridge_dir)
    real_rules = tmp_path / "real-rules"
    real_rules.mkdir()
    link = gemini_dir if linked_dir == "gemini" else gemini_dir / "config" / "rules"
    link.parent.mkdir(parents=True)
    link.symlink_to(
        link.name if linked_dir == "cyclic-rules" else real_rules, target_is_directory=True
    )

    expected_errors = (ValueError, OSError) if linked_dir == "cyclic-rules" else (ValueError,)
    with pytest.raises(expected_errors) as raised:
        write_agent_instructions(bridge_dir, "Startup text.")
    if isinstance(raised.value, ValueError):
        assert "isolated Gemini dir" in str(raised.value)

    assert list(real_rules.iterdir()) == []


def test_build_mcp_config_registers_omnigent_relay(tmp_path: Path) -> None:
    """build_mcp_config emits the shared serve-mcp relay command without enabledTools."""
    config = build_mcp_config(tmp_path, python_executable="python-test")
    server = config["mcpServers"]["omnigent"]
    assert server["command"] == "python-test"
    assert server["args"] == [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        str(tmp_path),
    ]
    # enabledTools is a visibility allowlist in agy and must stay omitted so
    # dynamically advertised relay tools (browser, memory, automations) stay visible.
    assert "enabledTools" not in server
    assert server["env"]["TMPDIR"]
    # The relay's HOME and data dir are pinned to the runner's so its bridge-root
    # validation matches where the bridge dir lives, even if a future agy launch
    # path customizes process environment.
    assert server["env"]["HOME"] == str(Path.home())
    assert server["env"]["OMNIGENT_DATA_DIR"] == str(data_dir())


def test_build_mcp_config_defaults_python_to_current_interpreter(tmp_path: Path) -> None:
    """Omitting python_executable uses sys.executable so the relay runs in our venv."""
    import sys

    server = build_mcp_config(tmp_path)["mcpServers"]["omnigent"]
    assert server["command"] == sys.executable


def test_write_mcp_config_targets_isolated_agy_gemini_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without a user config, the relay alone lands in the isolated agy Gemini dir, silently."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger=_mod.__name__):
        path = write_mcp_config(bridge_dir, python_executable="python-test")

    assert path == agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == build_mcp_config(bridge_dir, python_executable="python-test")
    assert payload["mcpServers"]["omnigent"]["command"] == "python-test"
    # The bridge token the shared relay requires is written into the bridge dir.
    assert json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))["token"]
    assert not [record for record in caplog.records if record.name == _mod.__name__]


def _write_user_mcp_config(fake_home: Path, payload: str) -> Path:
    real_config = fake_home / ".gemini" / "config" / "mcp_config.json"
    real_config.parent.mkdir(parents=True, exist_ok=True)
    real_config.write_text(payload, encoding="utf-8")
    return real_config


def test_write_mcp_config_inherits_user_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User ~/.gemini MCP servers are seeded beside the relay; the real file is untouched."""
    fake_home = tmp_path / "real-home"
    graft = {"command": "/usr/local/bin/graft", "args": ["mcp"], "env": {"GRAFT_INDEX": ".graft"}}
    user_payload = json.dumps(
        {"mcpServers": {"graft": graft, "graphify": {"command": "/usr/local/bin/graphify"}}}
    )
    real_config = _write_user_mcp_config(fake_home, user_payload)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"graft", "graphify", "omnigent"}
    assert servers["graft"] == graft
    assert servers["omnigent"]["command"] == "python-test"
    assert real_config.read_text(encoding="utf-8") == user_payload


def test_write_mcp_config_relay_wins_user_name_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user server named ``omnigent`` never displaces the session relay."""
    fake_home = tmp_path / "real-home"
    _write_user_mcp_config(
        fake_home, json.dumps({"mcpServers": {"omnigent": {"command": "/usr/local/bin/other"}}})
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    relay = build_mcp_config(bridge_dir, python_executable="python-test")["mcpServers"]
    assert servers == relay


@pytest.mark.parametrize(
    "payload",
    ["{not json", '{"mcpServers": "graft"}', None],
    ids=["not-json", "servers-string", "directory"],
)
def test_write_mcp_config_tolerates_malformed_user_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    payload: str | None,
) -> None:
    """A malformed or unreadable user config degrades to the relay alone, with a warning."""
    fake_home = tmp_path / "real-home"
    if payload is None:
        (fake_home / ".gemini" / "config" / "mcp_config.json").mkdir(parents=True)
    else:
        _write_user_mcp_config(fake_home, payload)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger=_mod.__name__):
        path = write_mcp_config(bridge_dir, python_executable="python-test")

    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == build_mcp_config(bridge_dir, python_executable="python-test")
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == _mod.__name__ and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1 and "seeding only the Omnigent relay" in warnings[0]


@pytest.mark.posix_only
def test_write_mcp_config_restricts_isolated_config_to_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inherited server env blocks can hold tokens, so only the owner may read the file."""
    fake_home = tmp_path / "real-home"
    _write_user_mcp_config(
        fake_home,
        json.dumps({"mcpServers": {"graft": {"command": "graft", "env": {"GRAFT_TOKEN": "s"}}}}),
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    # A looser file left by an earlier write must not keep its mode.
    stale = agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")
    stale.chmod(0o644)
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["graft"]["env"] == {
        "GRAFT_TOKEN": "s"
    }


def test_write_mcp_bridge_config_is_idempotent(tmp_path: Path) -> None:
    """A second write keeps the existing token so a live relay is not re-tokened."""
    write_mcp_bridge_config(tmp_path)
    first = (tmp_path / "bridge.json").read_text(encoding="utf-8")
    write_mcp_bridge_config(tmp_path)
    assert (tmp_path / "bridge.json").read_text(encoding="utf-8") == first


def test_seed_isolated_agy_home_seeds_platform_credentials_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """seed_isolated_agy_home copies platform OAuth markers + state."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (fake_home / ".gemini" / "oauth_creds.json").write_text(
        '{"access_token":"mac-token"}', encoding="utf-8"
    )
    (fake_home / ".gemini" / "antigravity-unified-session").touch()
    (fake_home / ".gemini" / "installation_id").write_text("root-install-id", encoding="utf-8")
    (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "linux-token", encoding="utf-8"
    )
    (fake_home / ".gemini" / "antigravity-cli" / "installation_id").write_text(
        "cli-install-id", encoding="utf-8"
    )
    # agy 1.6 file-backed storage (no OS keyring) needs both files to be signed in.
    unified_token = Path("antigravity-cli") / "antigravity-oauth-token-unified"
    unified_session = Path("antigravity-cli") / "antigravity-oauth-token-unified-session"
    (fake_home / ".gemini" / unified_token).write_text(
        '{"token":{"access_token":"unified-token"},"unified":true}', encoding="utf-8"
    )
    (fake_home / ".gemini" / unified_session).write_text("", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    env = seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert env == {}
    assert (iso_gemini / unified_token).read_text(encoding="utf-8") == (
        '{"token":{"access_token":"unified-token"},"unified":true}'
    )
    assert (iso_gemini / unified_session).is_file()
    assert (iso_gemini / "antigravity-unified-session").read_bytes() == b""
    # OAuth credentials are COPIED (never moved) into the isolated tree.
    macos_token = iso_gemini / "oauth_creds.json"
    linux_token = iso_gemini / "antigravity-cli" / "antigravity-oauth-token"
    assert macos_token.read_text(encoding="utf-8") == '{"access_token":"mac-token"}'
    assert linux_token.read_text(encoding="utf-8") == "linux-token"
    assert (iso_gemini / "installation_id").read_text(encoding="utf-8") == "root-install-id"
    assert (iso_gemini / "antigravity-cli" / "installation_id").read_text(
        encoding="utf-8"
    ) == "cli-install-id"
    # The real credential files are left in place.
    assert (fake_home / ".gemini" / "oauth_creds.json").read_text(encoding="utf-8") == (
        '{"access_token":"mac-token"}'
    )
    assert (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").read_text(
        encoding="utf-8"
    ) == "linux-token"
    # Onboarding + migration markers seeded so a headless launch never blocks.
    onboarding = iso_gemini / "antigravity-cli" / "cache" / "onboarding.json"
    assert json.loads(onboarding.read_text(encoding="utf-8"))["onboardingComplete"] is True
    assert (iso_gemini / "config" / ".migrated").is_file()


def test_seed_isolated_agy_home_preserves_existing_isolated_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing isolated trust keeps its order; the real settings' trust is appended."""
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(
        json.dumps({"colorScheme": "dark", "trustedWorkspaces": ["/real/repo"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.mkdir(parents=True)
    iso_gemini = agy_gemini_dir(bridge_dir)
    isolated_settings = iso_gemini / "antigravity-cli" / "settings.json"
    isolated_settings.parent.mkdir(parents=True)
    isolated_settings.write_text(
        json.dumps({"colorScheme": "solarized dark", "trustedWorkspaces": ["/existing"]}),
        encoding="utf-8",
    )

    seed_isolated_agy_home(bridge_dir)

    isolated = json.loads(isolated_settings.read_text(encoding="utf-8"))
    assert isolated["colorScheme"] == "solarized dark"
    assert isolated["trustedWorkspaces"] == ["/existing", "/real/repo"]
    assert str(workspace.resolve()) not in isolated["trustedWorkspaces"]
    # The user's real agy settings are never modified by this bridge-scoped seed.
    assert json.loads(real_settings.read_text(encoding="utf-8")) == {
        "colorScheme": "dark",
        "trustedWorkspaces": ["/real/repo"],
    }


def test_seed_isolated_agy_home_copies_real_settings_as_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh seed copies the user's real settings.json into the isolated dir.

    The real settings carry backend config agy needs at turn time — notably the
    ``gcp`` project/location block for GCP/enterprise logins, without which every
    turn fails server-side with ``invalid location: ""`` while the session still
    looks logged in. The user's ``statusLine`` is dropped from the copy because it
    replaces the footer the TUI delivery path reads.
    """
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(
        json.dumps(
            {
                "gcp": {"project": "acme-prod", "location": "global"},
                "statusLine": {"type": "command", "command": "status-line-script"},
                "theme": "dark",
                "trustedWorkspaces": ["/real/repo"],
            }
        ),
        encoding="utf-8",
    )
    real_bytes = real_settings.read_bytes()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    # Backend config and explicit trust survive the copy.
    assert isolated["gcp"] == {"project": "acme-prod", "location": "global"}
    assert isolated["theme"] == "dark"
    assert isolated["trustedWorkspaces"] == ["/real/repo"]
    assert str(workspace.resolve()) not in isolated["trustedWorkspaces"]
    assert "statusLine" not in isolated
    # The real settings file is never modified.
    assert real_settings.read_bytes() == real_bytes


def test_seed_isolated_agy_home_never_clobbers_existing_isolated_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-seed keeps the isolated settings file — per-session edits survive.

    Only a ``statusLine`` an earlier seed copied is removed from it.
    """
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text(
        json.dumps({"model": "session-pick", "statusLine": {"command": "status-line-script"}}),
        encoding="utf-8",
    )

    seed_isolated_agy_home(bridge_dir)

    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["model"] == "session-pick"
    assert "statusLine" not in isolated
    assert "theme" not in isolated
    assert isolated["permissions"]["allow"] == ["mcp(omnigent/*)"]


def test_seed_isolated_agy_home_merges_omnigent_mcp_allow_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP allow-rule merges into permissions.allow idempotently without mutating real home."""
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_payload = {
        "theme": "dark",
        "permissions": {
            "allow": ["mcp(other/*)"],
            "ask": ["shell(git push *)", "mcp(omnigent/*)"],
            "deny": ["shell(rm -rf *)", "mcp(omnigent/memory_search)"],
        },
    }
    real_settings.write_text(json.dumps(real_payload), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["theme"] == "dark"
    assert isolated["permissions"] == {
        "allow": ["mcp(other/*)", "mcp(omnigent/*)"],
        "ask": ["shell(git push *)", "mcp(omnigent/*)"],
        "deny": ["shell(rm -rf *)", "mcp(omnigent/memory_search)"],
    }
    assert json.loads(real_settings.read_text(encoding="utf-8")) == real_payload


# ---------------------------------------------------------------------------
# Workspace trust carried across sessions (_seed_isolated_agy_trusted_workspaces)
# ---------------------------------------------------------------------------


@pytest.fixture
def agy_trust_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Isolate the bridge root and the real home so trust seeding sees only test sessions.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: Bridge root holding every session directory and the host record.
    """
    root = tmp_path / "antigravity-native"
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", root)
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    return root


def _record_agy_trust(bridge_dir: Path, workspace: Path) -> None:
    """
    Simulate a write of *workspace* into agy's isolated ``trustedWorkspaces``.

    :param bridge_dir: Session whose isolated settings are updated.
    :param workspace: Folder written as given (unresolved).
    """
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    data.setdefault("trustedWorkspaces", []).append(str(workspace))
    settings.write_text(json.dumps(data), encoding="utf-8")


def _trusted_workspaces(bridge_dir: Path) -> list[object]:
    """
    Return the ``trustedWorkspaces`` agy reads for this session.

    :param bridge_dir: Session whose isolated settings to read.
    :returns: The list, or ``[]`` when unset.
    """
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    return json.loads(settings.read_text(encoding="utf-8")).get("trustedWorkspaces", [])


def _show_agy_trust_menu(bridge_dir: Path, agy_pane: _FakeAgyPane, workspace: Path) -> None:
    """
    Let the bridge's readiness check see agy's trust menu for *workspace*.

    :param bridge_dir: Session whose pane shows the menu.
    :param agy_pane: Fake pane installed as ``subprocess.run``.
    :param workspace: Folder the pane runs in, as tmux reports it.
    """
    # agy shows the menu as it starts, right after the runner advertises the launch.
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.workspace = str(workspace)
    agy_pane.screen = _AGY_TRUST_MENU_PANE
    with pytest.raises(RuntimeError, match="asking whether to trust"):
        _mod._wait_for_agy_prompt_ready(bridge_dir, _AGY_SOCKET, "main", timeout_s=0.5)


def _check_agy_ready(bridge_dir: Path, agy_pane: _FakeAgyPane) -> None:
    """
    Run the bridge's readiness check against an idle composer.

    :param bridge_dir: Session whose pane is checked.
    :param agy_pane: Fake pane installed as ``subprocess.run``.
    """
    agy_pane.screen = _AGY_IDLE_COMPOSER_PANE
    _mod._wait_for_agy_prompt_ready(bridge_dir, _AGY_SOCKET, "main", timeout_s=0.5)


def _answer_agy_trust_menu(bridge_dir: Path, agy_pane: _FakeAgyPane, workspace: Path) -> None:
    """
    Show agy's trust menu to the bridge, then answer "Yes" in the terminal as the user.

    :param bridge_dir: Session whose pane shows the menu.
    :param agy_pane: Fake pane installed as ``subprocess.run``.
    :param workspace: Folder the pane runs in; agy records it as given.
    """
    _show_agy_trust_menu(bridge_dir, agy_pane, workspace)
    _record_agy_trust(bridge_dir, workspace)
    _check_agy_ready(bridge_dir, agy_pane)


@pytest.mark.parametrize("seen_by", ["message_delivery", "terminal_watcher"])
def test_trust_answered_at_agy_menu_carries_to_later_sessions(
    agy_trust_root: Path,
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    caplog: pytest.LogCaptureFixture,
    seen_by: str,
) -> None:
    """
    The user's answer at a menu the bridge saw is recorded and outlives its session.

    The terminal watcher sees the menu when the user answers in the attached TUI
    with no message waiting on agy.
    """
    caplog.set_level(logging.INFO, logger=_mod.__name__)
    repo = tmp_path / "repo"
    repo.mkdir()
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)

    if seen_by == "message_delivery":
        _answer_agy_trust_menu(session, agy_pane, repo)
    else:
        write_tmux_target(session, socket_path=Path(_AGY_SOCKET), tmux_target="main")
        agy_pane.workspace = str(repo)
        terminal = TerminalInstance(
            name="agy",
            session_key="s1",
            socket_path=Path(_AGY_SOCKET),
            private_dir=tmp_path / "terminal",
            command="agy",
            args=[f"--gemini_dir={agy_gemini_dir(session)}"],
        )
        terminal._remember_pane_snapshot(_AGY_TRUST_MENU_PANE)
        assert _mod.native_input_ready("conv", terminal) is False
        _record_agy_trust(session, repo)
        # The tick as the user answers captured the menu just before agy wrote the entry.
        assert _mod.native_input_ready("conv", terminal) is False
        terminal._remember_pane_snapshot(_AGY_IDLE_COMPOSER_PANE)
        assert _mod.native_input_ready("conv", terminal) is True
    _mod._add_to_host_trust_record(str(repo))
    notices = [
        record.getMessage() for record in caplog.records if "will remember" in record.message
    ]
    assert notices == [
        "Omnigent will remember that you trusted "
        f"{repo} for later Antigravity sessions on this host. Run `omni agy "
        "--forget-trusted-folders` to forget it."
    ]
    assert not (session / "trust_pending.json").exists()
    shutil.rmtree(session)
    later = prepare_bridge_dir("bridge_later")
    seed_isolated_agy_home(later)

    assert _trusted_workspaces(later) == [str(repo)]
    assert agy_pane.typed == []


@pytest.mark.parametrize(
    "fault",
    [
        "no_menu_seen",
        "menu_seen_in_an_earlier_agy",
        "menu_seen_before_a_relaunch",
        "note_writable_by_others",
        "another_folder_written",
        "trusted_before_the_menu",
    ],
)
def test_trust_written_without_an_observed_answer_is_never_recorded(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane, fault: str
) -> None:
    """
    Trust reaching agy's settings any other way never becomes a host-wide decision.

    For example an older Omnigent pre-trusting the launch directory, a relaunched agy
    whose menu the bridge never saw (a new pane process, or a restarted container
    reusing the pid), a folder other than the one the menu asked about, or an entry
    already there when the menu showed.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)
    agy_pane.workspace = str(repo)
    if fault == "trusted_before_the_menu":
        _record_agy_trust(session, repo)
    if fault != "no_menu_seen":
        _show_agy_trust_menu(session, agy_pane, repo)
    if fault == "menu_seen_in_an_earlier_agy":
        agy_pane.pane_pid = "5151"
    elif fault == "menu_seen_before_a_relaunch":
        _mod.mint_agy_launch_id(session)
        write_tmux_target(session, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    elif fault == "note_writable_by_others":
        os.chmod(session / "trust_pending.json", 0o666)

    if fault != "trusted_before_the_menu":
        _record_agy_trust(session, other if fault == "another_folder_written" else repo)
    _check_agy_ready(session, agy_pane)
    later = prepare_bridge_dir("bridge_later")
    seed_isolated_agy_home(later)

    assert _trusted_workspaces(later) == []
    assert not _mod.host_trust_record_path().exists()
    assert not (session / "trust_pending.json").exists()


@pytest.mark.parametrize("delivery", ["message", "approval"])
def test_trust_written_after_omnigent_typed_into_agy_is_never_recorded(
    agy_trust_root: Path,
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    _fast_tmux_timeouts: None,
    delivery: str,
) -> None:
    """Once Omnigent's own keys reach the pane, a later trust entry may be their answer."""
    repo = tmp_path / "repo"
    repo.mkdir()
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)
    _show_agy_trust_menu(session, agy_pane, repo)
    agy_pane.reactions = {"paste-buffer": _AGY_DRAFT_PANE, "Enter": _AGY_RUNNING_PANE}

    if delivery == "message":
        # A spent readiness budget skips the check that would settle the note first.
        agy_pane.screen = _AGY_IDLE_COMPOSER_PANE
        inject_user_message_via_tui(session, content="hi", timeout_s=0.0)
    else:
        agy_pane.screen = _AGY_TOOL_APPROVAL_PANE
        send_interaction_keys_via_tui(session, "1", "Enter")
    assert agy_pane.typed
    _record_agy_trust(session, repo)
    _check_agy_ready(session, agy_pane)

    assert not _mod.host_trust_record_path().exists()


def test_recorded_trust_keeps_the_path_agy_wrote(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """
    A symlinked workspace stays the link agy wrote, though tmux reports the real folder.

    agy writes its ``$PWD``; resolving it would record a path agy never matches.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    link = tmp_path / "repo-link"
    link.symlink_to(repo)
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)

    _show_agy_trust_menu(session, agy_pane, repo.resolve())
    _record_agy_trust(session, link)
    _check_agy_ready(session, agy_pane)
    later = prepare_bridge_dir("bridge_later")
    seed_isolated_agy_home(later)

    assert _trusted_workspaces(later) == [str(link)]
    record = json.loads(_mod.host_trust_record_path().read_text(encoding="utf-8"))
    assert record == {"trustedWorkspaces": [str(link)]}


def test_clearing_recorded_trust_stops_new_sessions_inheriting_it(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """After a clear no new session inherits the folder, and seeded copies are not re-recorded."""
    repo = tmp_path / "repo"
    repo.mkdir()
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)
    _answer_agy_trust_menu(session, agy_pane, repo)
    inherited = prepare_bridge_dir("bridge_inherited")
    seed_isolated_agy_home(inherited)
    assert _trusted_workspaces(inherited) == [str(repo)]

    clear_recorded_agy_workspace_trust()
    _check_agy_ready(inherited, agy_pane)
    seed_isolated_agy_home(session)
    seed_isolated_agy_home(inherited)
    later = prepare_bridge_dir("bridge_later")
    seed_isolated_agy_home(later)

    assert _trusted_workspaces(later) == []
    assert not _mod.host_trust_record_path().exists()
    clear_recorded_agy_workspace_trust()


def test_concurrent_trust_records_and_seeds_keep_every_answer(
    agy_trust_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Racing recorders lose no answer, and racing seeds never read a torn record."""
    caplog.set_level(logging.WARNING, logger=_mod.__name__)
    answers_per_thread = 15
    failures: list[BaseException] = []

    def _record_answers(name: str) -> None:
        try:
            for index in range(answers_per_thread):
                _mod._add_to_host_trust_record(f"/work/{name}-{index}")
        except BaseException as exc:
            failures.append(exc)

    def _seed_sessions(name: str) -> None:
        try:
            for index in range(answers_per_thread):
                seed_isolated_agy_home(prepare_bridge_dir(f"bridge_{name}_{index}"))
        except BaseException as exc:
            failures.append(exc)

    threads = [
        threading.Thread(target=_record_answers, args=("a",)),
        threading.Thread(target=_record_answers, args=("b",)),
        threading.Thread(target=_seed_sessions, args=("seed_a",)),
        threading.Thread(target=_seed_sessions, args=("seed_b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert failures == []
    record = json.loads(_mod.host_trust_record_path().read_text(encoding="utf-8"))
    expected = {f"/work/{name}-{index}" for name in "ab" for index in range(answers_per_thread)}
    assert sorted(record["trustedWorkspaces"]) == sorted(expected)
    assert [entry.name for entry in agy_trust_root.glob("trusted_workspaces.json.*")] == []
    assert caplog.records == []


def test_seed_merges_real_and_recorded_trust_without_duplicates(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """Real-settings and recorded entries follow the isolated list, and no entry repeats."""
    real_settings = tmp_path / "real-home" / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_payload = {"theme": "dark", "trustedWorkspaces": ["/real/repo", "/shared"]}
    real_settings.write_text(json.dumps(real_payload), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    session = prepare_bridge_dir("bridge_session")
    seed_isolated_agy_home(session)
    _answer_agy_trust_menu(session, agy_pane, repo)

    later = prepare_bridge_dir("bridge_later")
    later_settings = agy_gemini_dir(later) / "antigravity-cli" / "settings.json"
    later_settings.parent.mkdir(parents=True)
    later_settings.write_text(
        json.dumps({"model": "session-pick", "trustedWorkspaces": ["/shared", "/existing"]}),
        encoding="utf-8",
    )
    seed_isolated_agy_home(later)

    isolated = json.loads(later_settings.read_text(encoding="utf-8"))
    assert isolated["model"] == "session-pick"
    assert isolated["trustedWorkspaces"] == ["/shared", "/existing", "/real/repo", str(repo)]
    assert json.loads(real_settings.read_text(encoding="utf-8")) == real_payload


def test_broad_trust_is_honored_only_from_the_users_agy_settings(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """``/`` and the home dir come only from agy's own settings, never the record or a menu."""
    home = tmp_path / "real-home"
    real_settings = home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"trustedWorkspaces": ["/", str(home)]}), encoding="utf-8")
    agy_trust_root.mkdir()
    record_path = _mod.host_trust_record_path()
    record = {"trustedWorkspaces": ["/", f"{home}/", "relative/repo", 7, "/work/repo"]}
    record_path.write_text(json.dumps(record), encoding="utf-8")
    os.chmod(record_path, 0o600)
    session = prepare_bridge_dir("bridge_session")

    seed_isolated_agy_home(session)
    assert _trusted_workspaces(session) == ["/", str(home), "/work/repo"]

    _answer_agy_trust_menu(session, agy_pane, home)
    assert json.loads(record_path.read_text(encoding="utf-8")) == record


@pytest.mark.parametrize("fault", ["malformed", "writable_by_others", "symlink"])
def test_unusable_host_record_is_ignored_and_left_untouched(
    agy_trust_root: Path, tmp_path: Path, agy_pane: _FakeAgyPane, fault: str
) -> None:
    """An unusable record adds no trust and is never overwritten; real settings still apply."""
    real_settings = tmp_path / "real-home" / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"trustedWorkspaces": ["/real/repo"]}), encoding="utf-8")
    agy_trust_root.mkdir()
    record_path = _mod.host_trust_record_path()
    planted = json.dumps({"trustedWorkspaces": ["/planted"]})
    if fault == "malformed":
        record_path.write_text("{corrupt", encoding="utf-8")
    elif fault == "writable_by_others":
        record_path.write_text(planted, encoding="utf-8")
        os.chmod(record_path, 0o666)
    else:
        target = tmp_path / "planted.json"
        target.write_text(planted, encoding="utf-8")
        record_path.symlink_to(target)
    original = record_path.read_bytes()
    repo = tmp_path / "repo"
    repo.mkdir()
    session = prepare_bridge_dir("bridge_session")

    seed_isolated_agy_home(session)
    _answer_agy_trust_menu(session, agy_pane, repo)

    assert _trusted_workspaces(session) == ["/real/repo", str(repo)]
    assert record_path.is_symlink() == (fault == "symlink")
    assert record_path.read_bytes() == original


@pytest.mark.parametrize("fault", ["read", "replace"])
def test_relay_permissions_preserve_settings_and_remove_temporary_files_after_io_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    bridge_dir = tmp_path / "bridge"
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    original = b'{"theme":"dark","permissions":{"deny":["mcp(other/write)"]}}'
    settings.write_bytes(original)
    read_text = Path.read_text

    def read(path: Path, *args: object, **kwargs: object) -> str:
        if path == settings:
            raise PermissionError("settings are unreadable")
        return read_text(path, *args, **kwargs)

    def replace(*_args: object) -> None:
        raise OSError("replacement failed")

    if fault == "read":
        monkeypatch.setattr(Path, "read_text", read)
    else:
        monkeypatch.setattr(_mod.os, "replace", replace)

    _mod._seed_isolated_agy_mcp_permissions(bridge_dir)

    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


@pytest.mark.parametrize("escaped_parent", ["gemini", "cli"])
def test_settings_seeders_leave_settings_outside_the_bridge_unchanged(
    tmp_path: Path, escaped_parent: str
) -> None:
    bridge_dir = tmp_path / "bridge"
    gemini_dir = agy_gemini_dir(bridge_dir)
    outside = tmp_path / "outside"
    settings = outside / (
        "antigravity-cli/settings.json" if escaped_parent == "gemini" else "settings.json"
    )
    settings.parent.mkdir(parents=True)
    original = b'{"theme":"dark","permissions":{"allow":["mcp(other/read)"]}}'
    settings.write_bytes(original)
    linked = gemini_dir if escaped_parent == "gemini" else gemini_dir / "antigravity-cli"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(outside, target_is_directory=True)
    real_home = tmp_path / "real-home"
    real_settings = real_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"trustedWorkspaces": ["/real/repo"]}), encoding="utf-8")

    _mod._seed_isolated_agy_mcp_permissions(bridge_dir)
    _mod._seed_isolated_agy_trusted_workspaces(bridge_dir, real_home)

    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


def test_seed_isolated_agy_home_populates_empty_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty or whitespace-only settings.json still receives the Omnigent allow-rule."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text("  \n", encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)

    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["permissions"] == {"allow": ["mcp(omnigent/*)"]}


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        "[]",
        json.dumps({"permissions": "not-an-object"}),
        json.dumps({"permissions": {"allow": "not-a-list"}}),
    ],
    ids=["invalid-json", "non-object-root", "non-object-permissions", "non-list-allow"],
)
def test_seed_isolated_agy_home_leaves_malformed_settings_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_content: str
) -> None:
    """Malformed or unexpected-shape isolated settings.json is left untouched."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text(raw_content, encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)

    assert iso_settings.read_text(encoding="utf-8") == raw_content


@pytest.mark.parametrize(
    "real_state",
    [
        pytest.param(
            {
                "consumerOnboardingComplete": True,
                "enterpriseOnboardingComplete": True,
                "onboardingComplete": True,
                "previousAuthMethod": "gcp",
            },
            id="enterprise",
        ),
        *(
            pytest.param(
                {
                    "consumerOnboardingComplete": False,
                    "enterpriseOnboardingComplete": False,
                    "onboardingComplete": False,
                    completed_flag: True,
                },
                id=f"only-{completed_flag}",
            )
            for completed_flag in (
                "consumerOnboardingComplete",
                "enterpriseOnboardingComplete",
                "onboardingComplete",
            )
        ),
    ],
)
def test_seed_isolated_agy_home_prefers_real_onboarding_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_state: dict[str, object]
) -> None:
    """A real marker with any completed flow is copied byte for byte over the synthetic default.

    The real marker carries auth-flow state the synthetic one lacks
    (``enterpriseOnboardingComplete``, ``previousAuthMethod``); without it an
    enterprise/GCP login re-enters the first-run wizard, which blocks TUI
    injection.
    """
    fake_home = tmp_path / "real-home"
    real_marker = fake_home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    real_marker.parent.mkdir(parents=True)
    real_content = json.dumps(real_state, indent=4)
    real_marker.write_text(real_content, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_marker = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "onboarding.json"
    assert iso_marker.read_bytes() == real_content.encode()


@pytest.mark.parametrize(
    ("real_content", "preserved", "readable"),
    [
        pytest.param(
            json.dumps(
                {
                    "consumerOnboardingComplete": False,
                    "enterpriseOnboardingComplete": False,
                    "onboardingComplete": False,
                    "previousAuthMethod": "api_key",
                }
            ),
            {"previousAuthMethod": "api_key"},
            True,
            id="all-flags-false",
        ),
        pytest.param("{}", {}, True, id="empty-object"),
        pytest.param("[]", {}, True, id="non-object"),
        pytest.param("[" * 10_000, {}, True, id="excessive-nesting"),
        pytest.param("{not json", {}, True, id="corrupt"),
        pytest.param(
            json.dumps({"onboardingComplete": True, "previousAuthMethod": "gcp"}),
            {},
            False,
            id="unreadable",
        ),
    ],
)
def test_seed_isolated_agy_home_completes_unfinished_real_onboarding_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_content: str,
    preserved: dict[str, object],
    readable: bool,
) -> None:
    """A real marker without a completed flow cannot reopen the first-run wizard."""
    fake_home = tmp_path / "real-home"
    real_marker = fake_home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    real_marker.parent.mkdir(parents=True)
    real_marker.write_text(real_content, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    if not readable:
        read_bytes = Path.read_bytes

        def unreadable(path: Path) -> bytes:
            if path == real_marker:
                raise PermissionError("marker unreadable")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", unreadable)

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_marker = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "onboarding.json"
    assert json.loads(iso_marker.read_text(encoding="utf-8")) == {
        **preserved,
        "consumerOnboardingComplete": True,
        "enterpriseOnboardingComplete": True,
        "onboardingComplete": True,
    }
    assert real_marker.read_text(encoding="utf-8") == real_content


def test_seed_isolated_agy_home_tolerates_absent_real_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no settings.json seeds cleanly — no spurious gcp block appears.

    Non-GCP (consumer subscription) users have no settings.json; seeding must
    not fail or inject a gcp key the user never configured.
    """
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    # Absent, or created by the trust/survey seeders without a gcp key.
    if iso_settings.exists():
        assert "gcp" not in json.loads(iso_settings.read_text(encoding="utf-8"))


def test_seed_isolated_agy_home_synthetic_onboarding_does_not_downgrade_enterprise_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synthetic onboarding marker never hard-wires enterpriseOnboardingComplete=false.

    When the real onboarding.json is absent (e.g. a cleared agy cache on a
    GCP-authenticated host), a synthetic marker with
    ``enterpriseOnboardingComplete: false`` re-triggers the first-run wizard
    for enterprise accounts, which blocks TUI injection. If the seeder writes
    the key at all, it must be True.
    """
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    # No real onboarding.json.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    onboarding_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "onboarding.json"
    onboarding = json.loads(onboarding_path.read_text(encoding="utf-8"))
    assert onboarding.get("onboardingComplete") is True
    if "enterpriseOnboardingComplete" in onboarding:
        assert onboarding["enterpriseOnboardingComplete"] is True


def test_seed_isolated_agy_home_tolerates_missing_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing OAuth token only means agy re-auths — never a hard failure."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    env = seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert env == {}
    # No token copied (none existed), but the isolated Gemini dir + markers still exist.
    assert not (iso_gemini / "antigravity-cli" / "antigravity-oauth-token").exists()
    assert (iso_gemini / "antigravity-cli" / "cache" / "onboarding.json").is_file()


def test_seed_isolated_agy_home_exposes_user_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's imported plugins (skills + hooks) are visible under --gemini_dir."""
    fake_home = tmp_path / "real-home"
    real_config = fake_home / ".gemini" / "config"
    (real_config / "plugins" / "superpowers" / "skills").mkdir(parents=True)
    (real_config / "plugins" / "superpowers" / "skills" / "brainstorming.md").write_text(
        "# brainstorming", encoding="utf-8"
    )
    manifest = json.dumps(
        {"imports": [{"name": "superpowers", "components": ["skills", "hooks"]}]}
    )
    (real_config / "import_manifest.json").write_text(manifest, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    # agy resolves plugins relative to --gemini_dir, so both the manifest and the
    # plugin payload must be reachable there or the session lists zero skills.
    assert json.loads((iso_config / "import_manifest.json").read_text(encoding="utf-8")) == (
        json.loads(manifest)
    )
    seeded_skill = iso_config / "plugins" / "superpowers" / "skills" / "brainstorming.md"
    assert seeded_skill.read_text(encoding="utf-8") == "# brainstorming"


def test_seed_isolated_agy_home_does_not_copy_plugin_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plugins are linked, not copied, so plugin updates are picked up live."""
    fake_home = tmp_path / "real-home"
    real_plugins = fake_home / ".gemini" / "config" / "plugins"
    (real_plugins / "superpowers").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_plugins = agy_gemini_dir(bridge_dir) / "config" / "plugins"
    assert iso_plugins.is_symlink()
    assert iso_plugins.resolve() == real_plugins.resolve()
    # A plugin installed/updated after the session started is still visible.
    (real_plugins / "later").mkdir()
    assert (iso_plugins / "later").is_dir()


def test_seed_isolated_agy_home_plugin_seed_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-seeding an existing bridge dir does not fail on the existing link."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "config" / "plugins").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_plugins = agy_gemini_dir(bridge_dir) / "config" / "plugins"
    assert iso_plugins.is_symlink()


def test_seed_isolated_agy_home_tolerates_absent_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no imported plugins seeds cleanly — no link, no manifest."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    assert not (iso_config / "plugins").exists()
    assert not (iso_config / "import_manifest.json").exists()
    # The rest of the seed still landed.
    assert (iso_config / ".migrated").is_file()


def test_seed_isolated_agy_home_seeds_user_global_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_config = fake_home / ".gemini" / "config"
    real_config.mkdir(parents=True)
    hooks_payload = json.dumps(
        {"no-verify-gate": {"PreToolUse": [{"matcher": "run_command", "hooks": []}]}}
    )
    (real_config / "hooks.json").write_text(hooks_payload, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert json.loads(iso_hooks.read_text(encoding="utf-8")) == json.loads(hooks_payload)
    assert (real_config / "hooks.json").read_text(encoding="utf-8") == hooks_payload


def test_seed_isolated_agy_home_reseed_refreshes_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    real_hooks.parent.mkdir(parents=True)
    real_hooks.write_text('{"old-gate": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    real_hooks.write_text('{"new-gate": {}}', encoding="utf-8")
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert json.loads(iso_hooks.read_text(encoding="utf-8")) == {"new-gate": {}}


def test_seed_isolated_agy_home_hooks_are_copied_not_linked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    real_hooks.parent.mkdir(parents=True)
    real_hooks.write_text('{"gate": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert not iso_hooks.is_symlink()
    other_bridge = tmp_path / "other-bridge"
    seed_isolated_agy_home(other_bridge)
    iso_hooks.write_text('{"session-edit": {}}', encoding="utf-8")
    assert real_hooks.read_text(encoding="utf-8") == '{"gate": {}}'
    other_hooks = agy_gemini_dir(other_bridge) / "config" / "hooks.json"
    assert json.loads(other_hooks.read_text()) == {"gate": {}}


def test_seed_isolated_agy_home_tolerates_absent_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    assert not (iso_config / "hooks.json").exists()
    assert (iso_config / ".migrated").is_file()


@pytest.fixture
def global_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home with spaces ' $HOME"
    hooks = home / ".gemini" / "config" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text('{"example": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return hooks


@pytest.mark.posix_only
@pytest.mark.parametrize("event", ["PreToolUse", "PreInvocation"])
@pytest.mark.parametrize("script_path", ["../hooks/check.sh", "./scripts/check.sh", "absolute"])
def test_seed_isolated_agy_hooks_preserves_command_behavior(
    tmp_path: Path, global_hooks: Path, event: str, script_path: str
) -> None:
    script = global_hooks.parent / ("check.sh" if script_path == "absolute" else script_path)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "#!/bin/sh\ncat message.txt\ncat\nprintf 'diagnostic' >&2\nexit 23\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    (global_hooks.parent / "message.txt").write_text("relative data\n", encoding="utf-8")
    script_command = str(script) if script_path == "absolute" else script_path
    command = f"printf 'prefix: '; {shlex.quote(script_command)}"
    handler = {"command": command, "timeout": 10}
    handlers = (
        [handler] if event == "PreInvocation" else [{"matcher": "run_command", "hooks": [handler]}]
    )
    source = json.dumps({"example": {"enabled": True, event: handlers}})
    global_hooks.write_text(source, encoding="utf-8")
    bridge = tmp_path / "bridge"

    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    copied = json.loads(isolated.read_text())
    seeded_handler = copied["example"][event][0]
    if event == "PreToolUse":
        seeded_handler = seeded_handler["hooks"][0]
    for cwd, shell_command in (
        (global_hooks.parent, command),
        (isolated.parent, seeded_handler["command"]),
    ):
        result = subprocess.run(
            ["sh", "-c", shell_command],
            cwd=cwd,
            input="stdin payload",
            text=True,
            capture_output=True,
        )
        assert (result.returncode, result.stdout, result.stderr) == (
            23,
            "prefix: relative data\nstdin payload",
            "diagnostic",
        )
    assert global_hooks.read_text() == source
    original_copy = isolated.read_text()
    seed_isolated_agy_home(bridge)
    assert isolated.read_text() == original_copy
    seeded_handler["command"] = command
    assert copied == json.loads(source)


def test_seed_isolated_agy_hooks_removes_deleted_source(
    tmp_path: Path, global_hooks: Path
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    assert isolated.is_file()

    global_hooks.unlink()
    seed_isolated_agy_home(bridge)

    assert not isolated.exists()


@pytest.mark.posix_only
@pytest.mark.parametrize("source_exists", [True, False])
def test_seed_isolated_agy_hooks_does_not_follow_destination_symlink(
    tmp_path: Path, global_hooks: Path, source_exists: bool
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    target = tmp_path / "unrelated-file"
    target.write_text("keep this content", encoding="utf-8")
    target.chmod(0o640)
    isolated.unlink()
    isolated.symlink_to(target)
    if not source_exists:
        global_hooks.unlink()

    seed_isolated_agy_home(bridge)

    assert target.read_text() == "keep this content"
    assert target.stat().st_mode & 0o777 == 0o640
    assert not isolated.is_symlink()
    assert isolated.exists() == source_exists
    if source_exists:
        assert isolated.stat().st_mode & 0o777 == 0o600
        assert json.loads(isolated.read_text()) == {"example": {}}


@pytest.mark.parametrize("failure", ["read", "parse", "write", "replace"])
def test_seed_isolated_agy_hooks_keeps_previous_copy_on_refresh_error(
    tmp_path: Path,
    global_hooks: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    previous = isolated.read_bytes()
    global_hooks.write_text('{"updated": {}}', encoding="utf-8")
    if failure == "read":
        read_text = Path.read_text

        def unreadable(path: Path, *args, **kwargs):
            if path == global_hooks:
                raise PermissionError("source unreadable")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
    elif failure == "parse":
        global_hooks.write_text("{invalid json", encoding="utf-8")
    elif failure == "write":

        def interrupted_write(payload, stream, **kwargs):
            stream.write('{"partial":')
            raise OSError("write interrupted")

        monkeypatch.setattr(_mod.json, "dump", interrupted_write)
    else:
        replace = os.replace

        def failed_replace(src, dst):
            if dst == isolated:
                raise OSError("replace failed")
            return replace(src, dst)

        monkeypatch.setattr(_mod.os, "replace", failed_replace)

    seed_isolated_agy_home(bridge)

    assert isolated.read_bytes() == previous
    assert not list(isolated.parent.glob("hooks.json.*"))
    assert "Could not refresh Antigravity hooks" in caplog.text


def test_seed_isolated_agy_home_exposes_user_skill_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agy's Global and Shared skill trees resolve under ``--gemini_dir``.

    The ``/skills`` menu enumerates these from the REAL home, so a session that
    cannot resolve them there would offer a skill agy then fails to expand.
    """
    fake_home = tmp_path / "real-home"
    real_global = fake_home / ".gemini" / "antigravity-cli" / "skills"
    real_shared = fake_home / ".gemini" / "skills"
    (real_global / "global-skill").mkdir(parents=True)
    (real_global / "global-skill" / "SKILL.md").write_text("# global", encoding="utf-8")
    (real_shared / "shared-skill").mkdir(parents=True)
    (real_shared / "shared-skill" / "SKILL.md").write_text("# shared", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    iso_global = iso_gemini / "antigravity-cli" / "skills"
    iso_shared = iso_gemini / "skills"
    # Linked, not copied: a skill authored mid-session is visible immediately.
    assert iso_global.is_symlink() and iso_shared.is_symlink()
    assert (iso_global / "global-skill" / "SKILL.md").read_text(encoding="utf-8") == "# global"
    assert (iso_shared / "shared-skill" / "SKILL.md").read_text(encoding="utf-8") == "# shared"
    (real_shared / "later").mkdir()
    assert (iso_shared / "later").is_dir()


@pytest.mark.parametrize("symlink_source", [False, True])
def test_seed_isolated_agy_home_exposes_config_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink_source: bool
) -> None:
    fake_home = tmp_path / "real-home"
    config = fake_home / ".gemini" / "config"
    source = config / "skills"
    target = tmp_path / "skill-store" if symlink_source else source
    target.mkdir(parents=True)
    if symlink_source:
        config.mkdir(parents=True)
        source.symlink_to(target, target_is_directory=True)
    (config / "unrelated.json").write_text("{}", encoding="utf-8")
    skill = target / "config-skill" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("# config", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    bridge_dir = tmp_path / "bridge"

    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    isolated_config = agy_gemini_dir(bridge_dir) / "config"
    isolated_skills = isolated_config / "skills"
    assert isolated_skills.is_symlink()
    assert isolated_skills.readlink() == target.resolve()
    assert (isolated_skills / skill.parent.name / skill.name).read_text(
        encoding="utf-8"
    ) == "# config"
    assert not isolated_config.is_symlink()
    assert not (isolated_config / "unrelated.json").exists()
    assert sorted(path.name for path in config.iterdir()) == ["skills", "unrelated.json"]
    assert sorted(path.name for path in target.iterdir()) == ["config-skill"]


def test_seed_isolated_agy_home_preserves_existing_config_skills_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "config" / "skills").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    bridge_dir = tmp_path / "bridge"
    isolated_skills = agy_gemini_dir(bridge_dir) / "config" / "skills"
    isolated_skills.mkdir(parents=True)
    existing = isolated_skills / "existing"
    existing.mkdir()

    seed_isolated_agy_home(bridge_dir)

    assert not isolated_skills.is_symlink()
    assert existing.is_dir()


def test_seed_isolated_agy_home_skill_dir_seed_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-seeding an existing bridge dir does not fail on the existing links."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli" / "skills").mkdir(parents=True)
    (fake_home / ".gemini" / "skills").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert (iso_gemini / "antigravity-cli" / "skills").is_symlink()
    assert (iso_gemini / "skills").is_symlink()


def test_seed_isolated_agy_home_tolerates_absent_skill_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no Global/Shared skills seeds cleanly — no links, no failure."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert not (iso_gemini / "skills").exists()
    assert not (iso_gemini / "antigravity-cli" / "skills").exists()
    assert not (iso_gemini / "config" / "skills").exists()
    # agy owns ``antigravity-cli`` itself; seeding must not have clobbered it.
    assert (iso_gemini / "antigravity-cli" / "cache" / "onboarding.json").is_file()


def test_seed_isolated_agy_home_skill_links_never_mutate_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding links INTO the real skill trees; it never writes through them."""
    fake_home = tmp_path / "real-home"
    real_shared = fake_home / ".gemini" / "skills"
    real_shared.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    assert sorted(p.name for p in real_shared.iterdir()) == []


def test_seed_isolated_agy_home_exposes_user_global_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agy's global rule files and ``config/rules/`` resolve under ``--gemini_dir``.

    agy reads global rules only from the Gemini dir it runs under, so an
    unlinked isolated dir silently drops every rule the user's interactive agy
    applies. Links (not copies) keep a mid-session edit visible; a rule path the
    user lacks seeds nothing; re-seeding an existing bridge dir is a no-op.
    """
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    (real_gemini / "config" / "rules").mkdir(parents=True)
    (real_gemini / "GEMINI.md").write_text("root gemini", encoding="utf-8")
    (real_gemini / "config" / "AGENTS.md").write_text("config agents", encoding="utf-8")
    (real_gemini / "config" / "rules" / "style.md").write_text("always on", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    for rel in ("GEMINI.md", "config/AGENTS.md", "config/rules"):
        assert (iso_gemini / rel).is_symlink(), rel
    assert (iso_gemini / "GEMINI.md").read_text(encoding="utf-8") == "root gemini"
    assert (iso_gemini / "config" / "rules" / "style.md").read_text(
        encoding="utf-8"
    ) == "always on"
    (real_gemini / "GEMINI.md").write_text("edited", encoding="utf-8")
    assert (iso_gemini / "GEMINI.md").read_text(encoding="utf-8") == "edited"
    assert not (iso_gemini / "AGENTS.md").exists()
    assert not (iso_gemini / "config" / "GEMINI.md").exists()


def test_agy_home_dir_is_under_bridge_dir(tmp_path: Path) -> None:
    """The isolated state parent is a child of the per-session bridge dir."""
    bridge_dir = tmp_path / "bridge"
    assert agy_home_dir(bridge_dir).parent == bridge_dir


def test_agy_gemini_dir_is_under_agy_home_dir(tmp_path: Path) -> None:
    """The isolated Gemini dir is passed to agy via --gemini_dir."""
    bridge_dir = tmp_path / "bridge"
    assert agy_gemini_dir(bridge_dir) == agy_home_dir(bridge_dir) / ".gemini"


def test_seeding_and_mcp_config_never_mutate_real_gemini_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux non-regression: the user's real ``~/.gemini`` is read-only to setup.

    This is the central promise of the ``--gemini_dir`` design: keeping the real
    ``HOME`` must NOT reintroduce the clobber/concurrency footgun the prior
    isolated-HOME design avoided. Both setup steps that touch the real
    ``~/.gemini`` — ``seed_isolated_agy_home`` (COPIES the OAuth markers out) and
    ``write_mcp_config`` (writes the relay config) — must leave a fully populated
    real ``~/.gemini`` (interactive-agy user with their own MCP config) byte-for-byte
    untouched, writing only under the per-session isolated Gemini dir.
    """
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    (real_gemini / "antigravity-cli").mkdir(parents=True)
    (real_gemini / "config").mkdir(parents=True)
    # Populate the real tree as a logged-in interactive-agy user would have it,
    # including their OWN mcp_config.json the design must never clobber.
    seeded_files = {
        real_gemini / "oauth_creds.json": '{"access_token":"mac-token"}',
        real_gemini / "installation_id": "root-install-id",
        real_gemini / "antigravity-cli" / "antigravity-oauth-token": "linux-token",
        real_gemini / "antigravity-cli" / "installation_id": "cli-install-id",
        real_gemini / "config" / "mcp_config.json": '{"mcpServers":{"user_own":{}}}',
    }
    for path, body in seeded_files.items():
        path.write_text(body, encoding="utf-8")
    before = {path: path.read_text(encoding="utf-8") for path in seeded_files}
    real_listing_before = sorted(
        p.relative_to(real_gemini).as_posix() for p in real_gemini.rglob("*")
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    write_mcp_config(bridge_dir, python_executable="python-test")

    # Every real file is byte-for-byte unchanged: nothing copied OUT was mutated,
    # and the user's own mcp_config.json was NOT overwritten by the relay config.
    for path, original in before.items():
        assert path.read_text(encoding="utf-8") == original
    # No new files leaked into the real tree (e.g. a relay config under real config/).
    real_listing_after = sorted(
        p.relative_to(real_gemini).as_posix() for p in real_gemini.rglob("*")
    )
    assert real_listing_after == real_listing_before
    # The relay config DID land in the isolated tree (positive control).
    assert (agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json").is_file()


# ---------------------------------------------------------------------------
# Interaction-prompt TUI delivery (send_interaction_keys_via_tui) — #1200
# ---------------------------------------------------------------------------


def test_send_interaction_keys_via_tui_sends_one_send_keys_invocation(
    tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """The verdict keys go out as ONE ``send-keys`` so digit + Enter stay together."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _AGY_TOOL_APPROVAL_PANE

    send_interaction_keys_via_tui(bridge_dir, "1", "Enter")

    assert agy_pane.typed == [["tmux", "-S", _AGY_SOCKET, "send-keys", "-t", "main", "1", "Enter"]]


def test_send_interaction_keys_via_tui_reject_sequence(
    tmp_path: Path, agy_pane: _FakeAgyPane
) -> None:
    """A reject verdict's ``4`` + Enter sequence is forwarded verbatim."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _AGY_TOOL_APPROVAL_PANE

    send_interaction_keys_via_tui(bridge_dir, "4", "Enter")

    assert agy_pane.typed == [["tmux", "-S", _AGY_SOCKET, "send-keys", "-t", "main", "4", "Enter"]]


@pytest.mark.parametrize("menu_pane", [_AGY_TRUST_MENU_PANE, _AGY_BOXED_TRUST_MENU_PANE])
def test_send_interaction_keys_via_tui_refuses_at_workspace_trust_menu(
    tmp_path: Path, agy_pane: _FakeAgyPane, menu_pane: str
) -> None:
    """An approval's ``1`` + Enter would answer agy's trust menu "Yes", so nothing is sent."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = menu_pane

    with pytest.raises(RuntimeError, match="agy is asking whether to trust /work/repo"):
        send_interaction_keys_via_tui(bridge_dir, "1", "Enter")

    assert agy_pane.typed == []


def test_send_interaction_keys_via_tui_raises_without_target(tmp_path: Path) -> None:
    """No advertised tmux target → a clear RuntimeError (no silent drop)."""
    with pytest.raises(RuntimeError, match="tmux target not advertised"):
        send_interaction_keys_via_tui(tmp_path / "bridge", "1", "Enter")


def test_send_interaction_keys_via_tui_raises_when_pane_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exited agy pane → RuntimeError so the bridge logs the best-effort miss."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        # has-session reports the pane is gone (non-zero exit).
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no longer running"):
        send_interaction_keys_via_tui(bridge_dir, "1", "Enter")


def test_send_interaction_keys_via_tui_rejects_empty_keys(tmp_path: Path) -> None:
    """No keys is a programming error, not an empty send-keys call."""
    with pytest.raises(RuntimeError, match="at least one key"):
        send_interaction_keys_via_tui(tmp_path / "bridge")


@pytest.mark.parametrize(
    ("screen", "capture_fault", "running"),
    [
        (_AGY_IDLE_COMPOSER_PANE, None, False),
        (_AGY_RUNNING_PANE, None, True),
        (_AGY_TOOL_APPROVAL_PANE, None, False),
        (_AGY_IDLE_COMPOSER_PANE, "exit_status", None),
    ],
    ids=["idle-composer", "running", "approval-menu", "unreadable"],
)
def test_agy_turn_on_screen_reads_the_running_footer(
    tmp_path: Path,
    agy_pane: _FakeAgyPane,
    screen: str,
    capture_fault: str | None,
    running: bool | None,
) -> None:
    """A pane that cannot be read, or no advertised terminal, is unknown; nothing is typed."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen
    agy_pane.capture_fault = capture_fault

    assert agy_turn_on_screen(bridge_dir) is running
    assert agy_turn_on_screen(tmp_path / "no-terminal") is None
    assert agy_pane.typed == []


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("/clear", True),
        ("/model", True),
        ("/help\n", True),
        ("/resume 3f2a", True),
        ("/effort high", True),
        ("/credits", True),
        ("/statusline off", True),
        ("/codesearch -F TODO", True),
        ("/logout", True),
        ("/btw why is the build slow?", True),
        ("/theme", True),
        ("/theme dracula", True),
        ("/plugin", True),
        ("/plugin list", True),
        ("/plugin install linter@marketplace", True),
        ("/plugin disconnect github", True),
        ("/theme make it ocean blue", False),
        ("/plugin that adds a linter", False),
        ("/review the diff", False),
        ("/path/to/file is broken", False),
        ("/", False),
        ("clear the cache", False),
        ("", False),
    ],
)
def test_agy_no_turn_command_knows_only_agys_own_commands(text: str, command: bool) -> None:
    """Only agy's built-in commands run no turn; a skill or a path is a prompt."""
    assert agy_no_turn_command(text) is command


def _agy_settings_path(home: Path) -> Path:
    return home / ".gemini" / "antigravity-cli" / "settings.json"


def test_ensure_agy_feedback_survey_disabled_creates_missing_settings(tmp_path: Path) -> None:
    """A home with no settings.json gets one carrying just the disable key."""
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "showFeedbackSurvey": False
    }


def test_ensure_agy_settings_selects_gemini_for_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated settings activate agy's direct Gemini API-key provider."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "modelProvider": "gemini",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_settings_clears_gemini_provider_when_api_key_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed OAuth session is not trapped on stale API-key configuration."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    ensure_agy_feedback_survey_disabled(tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY")

    ensure_agy_feedback_survey_disabled(tmp_path)

    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "showFeedbackSurvey": False
    }


def test_ensure_agy_settings_preserves_non_gemini_provider_without_api_key(
    tmp_path: Path,
) -> None:
    """Provider cleanup does not overwrite another explicitly selected backend."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"modelProvider": "vertex", "showFeedbackSurvey": False}),
        encoding="utf-8",
    )

    ensure_agy_feedback_survey_disabled(tmp_path)

    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "modelProvider": "vertex",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_feedback_survey_disabled_merges_preserving_keys(tmp_path: Path) -> None:
    """The user's other settings (model/trustedWorkspaces/…) survive the merge."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "enableTelemetry": False,
                "model": "Gemini 3.5 Flash (High)",
                "trustedWorkspaces": ["/work/a"],
            }
        ),
        encoding="utf-8",
    )
    ensure_agy_feedback_survey_disabled(tmp_path)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["showFeedbackSurvey"] is False
    assert data["model"] == "Gemini 3.5 Flash (High)"
    assert data["trustedWorkspaces"] == ["/work/a"]
    assert data["enableTelemetry"] is False


def test_ensure_agy_feedback_survey_disabled_idempotent_no_rewrite(tmp_path: Path) -> None:
    """Already-false short-circuits before any (reformatting) rewrite."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    original = '{"showFeedbackSurvey": false, "model": "x"}'  # compact + unsorted
    settings.write_text(original, encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    # Untouched byte-for-byte: the function returned at the already-disabled guard
    # rather than rewriting (which would indent + sort the keys).
    assert settings.read_text(encoding="utf-8") == original


def test_ensure_agy_feedback_survey_disabled_skips_malformed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A malformed settings.json is left untouched (never clobbered)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text("{ not valid json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)
    assert settings.read_text(encoding="utf-8") == "{ not valid json"
    assert "not valid JSON" in caplog.text


def test_ensure_agy_feedback_survey_disabled_skips_non_dict(tmp_path: Path) -> None:
    """A JSON file that isn't an object is left untouched."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text('["a", "b"]', encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert settings.read_text(encoding="utf-8") == '["a", "b"]'


def test_ensure_agy_feedback_survey_disabled_leaves_non_utf8_untouched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Non-UTF-8 bytes must not crash the launch nor clobber the file (#1494 review)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b"\xff\xfe not valid utf-8 \x00")
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)  # must NOT raise
    assert settings.read_bytes() == b"\xff\xfe not valid utf-8 \x00"
    assert "not valid UTF-8" in caplog.text


def test_ensure_agy_feedback_survey_disabled_skips_unreadable_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An existing-but-unreadable file (OSError != FileNotFoundError) is not clobbered."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text('{"model": "x"}', encoding="utf-8")

    def _boom(self: Path, *args: object, **kwargs: object) -> str:
        raise PermissionError("unreadable")

    monkeypatch.setattr(Path, "read_text", _boom)
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)
    # Path.read_text is patched, so read back via the builtin open.
    with open(settings, encoding="utf-8") as handle:
        assert handle.read() == '{"model": "x"}'
    assert "could not read" in caplog.text


def test_ensure_agy_feedback_survey_disabled_on_empty_file(tmp_path: Path) -> None:
    """An empty settings.json is treated as create-fresh."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text("", encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(settings.read_text(encoding="utf-8")) == {"showFeedbackSurvey": False}


def test_ensure_agy_feedback_survey_disabled_flips_true_to_false(tmp_path: Path) -> None:
    """An explicit ``true`` is flipped to ``false`` (other keys preserved)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"showFeedbackSurvey": True, "model": "x"}), encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data == {"showFeedbackSurvey": False, "model": "x"}


def test_ensure_agy_feedback_survey_disabled_follows_symlink(tmp_path: Path) -> None:
    """A symlinked settings.json (dotfiles) is followed, not replaced (agy review)."""
    real = tmp_path / "dotfiles" / "agy-settings.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps({"model": "x"}), encoding="utf-8")
    link = _agy_settings_path(tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    ensure_agy_feedback_survey_disabled(tmp_path)
    # The symlink is preserved (not clobbered into a regular file) and the real
    # target gained the key.
    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {
        "model": "x",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_feedback_survey_disabled_write_failure_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A write-side OSError is swallowed + logged so the launch is never broken (#1494 review).

    The read of an existing-but-unreadable file is already covered; this exercises
    the WRITE phase guarantee — a failing atomic replace must not propagate out of
    a best-effort helper called inline on the launch path.
    """
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "x"}), encoding="utf-8")

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    # os.replace is the last step of the atomic write; failing it stresses the
    # finally-cleanup + outer best-effort guard together.
    monkeypatch.setattr(_mod.os, "replace", _boom)
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)  # must NOT raise
    # The original file is untouched (the failed write never landed) and no stray
    # temp file is left behind in the settings dir.
    assert json.loads(settings.read_text(encoding="utf-8")) == {"model": "x"}
    leftover = [p.name for p in settings.parent.iterdir() if p.name != settings.name]
    assert leftover == []
    assert "could not write" in caplog.text


# ── owner-pid marker + orphan prune (bridge-dir reaping) ────────────────────


def test_prepare_bridge_dir_writes_owner_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_bridge_dir records the creating pid so the periodic sweep can
    prune the dir only when its owner is provably dead."""
    import os

    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")

    bridge_dir = _mod.prepare_bridge_dir("bridge_owner")

    assert (bridge_dir / "owner.pid").read_text(encoding="utf-8").splitlines()[0] == str(
        os.getpid()
    )


_RETENTION_NOW = 2_000_000_000.0


def _conversations_dir(bridge_dir: Path) -> Path:
    """agy's conversation store under the bridge's isolated ``--gemini_dir``."""
    return agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"


def _dead_owner_bridge(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner_marker_age_s: float,
) -> Path:
    """Create a dead-owner bridge under *root* with the sweep's clock frozen."""
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    monkeypatch.setattr(_mod.time, "time", lambda: _RETENTION_NOW)
    bridge_dir = root / "deadowner"
    bridge_dir.mkdir(parents=True)
    owner_marker = bridge_dir / "owner.pid"
    write_dead_owner_marker(owner_marker)
    marked_at = _RETENTION_NOW - owner_marker_age_s
    os.utime(owner_marker, (marked_at, marked_at))
    return bridge_dir


def test_prune_orphaned_bridge_dirs_retains_recent_dead_owner_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recently prepared bridge survives whole, even before agy minted a conversation."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native", monkeypatch, owner_marker_age_s=60
    )
    (dead_dir / "state.json").write_text("{}", encoding="utf-8")
    (dead_dir / "bridge.json").write_text("secret", encoding="utf-8")

    owner_text = (dead_dir / "owner.pid").read_text(encoding="utf-8")
    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert (dead_dir / "owner.pid").read_text(encoding="utf-8") == owner_text
    assert (dead_dir / "bridge.json").read_text(encoding="utf-8") == "secret"


def test_prune_orphaned_bridge_dirs_removes_expired_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead-owner bridge inactive for 7 days is removed with its conversation store."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS
    for name in ("7d5e1c2a.db", "7d5e1c2a.db-wal", "7d5e1c2a.db-shm"):
        (conversations / name).write_bytes(b"history")
        os.utime(conversations / name, (expired_at, expired_at))
    unrelated = conversations / "index.json"
    unrelated.write_text("{}", encoding="utf-8")
    os.utime(unrelated, (_RETENTION_NOW - 60, _RETENTION_NOW - 60))
    # A recent name that merely contains ".db" is not a conversation database;
    # it must not keep an otherwise expired bridge alive.
    backup = conversations / "7d5e1c2a.db.backup"
    backup.write_bytes(b"stale copy")
    os.utime(backup, (_RETENTION_NOW - 60, _RETENTION_NOW - 60))

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()


def test_prune_orphaned_bridge_dirs_removes_bridge_with_non_directory_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired bridge whose conversation path is not a directory is reclaimed."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.parent.mkdir(parents=True)
    conversations.write_bytes(b"not a directory")

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()


@pytest.mark.parametrize("recent_suffix", [".db", ".db-wal", ".db-shm"])
def test_prune_orphaned_bridge_dirs_uses_latest_conversation_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recent_suffix: str,
) -> None:
    """A recent database or SQLite sidecar keeps a bridge whose marker and other files are old."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1
    conversation_files = []
    for suffix in (".db", ".db-wal", ".db-shm"):
        conversation_file = conversations / f"7d5e1c2a{suffix}"
        conversation_file.write_bytes(b"history")
        modified_at = _RETENTION_NOW - 60 if suffix == recent_suffix else expired_at
        os.utime(conversation_file, (modified_at, modified_at))
        conversation_files.append(conversation_file)

    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert all(
        conversation_file.read_bytes() == b"history" for conversation_file in conversation_files
    )


def _fail_conversation_listing(monkeypatch: pytest.MonkeyPatch, conversations: Path) -> None:
    """Make listing the conversations directory raise."""
    real_listdir = os.listdir

    def _failing_listdir(path: object = ".") -> list[str]:
        if Path(path) == conversations:
            raise PermissionError("conversation store unreadable")
        return real_listdir(path)

    monkeypatch.setattr(_mod.os, "listdir", _failing_listdir)


def _fail_path_stat(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Make ``Path.stat()`` raise for *target* only, leaving other paths intact."""
    real_stat = Path.stat

    def _failing_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if Path(self) == target:
            raise PermissionError(f"{target} is unreadable")
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", _failing_stat)


@pytest.mark.parametrize(
    "install_failure",
    [
        pytest.param(
            lambda mp, convs, db: _fail_conversation_listing(mp, convs),
            id="directory-listing",
        ),
        pytest.param(lambda mp, convs, db: _fail_path_stat(mp, convs), id="directory-stat"),
        pytest.param(lambda mp, convs, db: _fail_path_stat(mp, db), id="database-stat"),
    ],
)
def test_prune_orphaned_bridge_dirs_retains_bridge_when_conversation_scan_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    install_failure: Callable[[pytest.MonkeyPatch, Path, Path], None],
) -> None:
    """An unreadable conversation store fails closed instead of deleting the bridge.

    Covers each separately handled filesystem probe: the directory listing, the
    conversations-directory ``stat()``, and the per-database ``stat()``.
    """
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    database = conversations / "7d5e1c2a.db"
    database.write_bytes(b"history")
    os.utime(database, (_RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1,) * 2)

    install_failure(monkeypatch, conversations, database)

    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert dead_dir.exists()
    assert database.read_bytes() == b"history"


def test_prune_orphaned_bridge_dirs_keeps_live_and_unmarked_bridges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only expired dead-owner bridges go; live-owner and unmarked bridges remain even when old."""
    root = tmp_path / "antigravity-native"
    dead_dir = _dead_owner_bridge(
        root, monkeypatch, owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1
    )
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda pid: pid == os.getpid())
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1

    live_dir = root / "liveowner"
    live_dir.mkdir()
    live_marker = live_dir / "owner.pid"
    live_marker.write_text(str(os.getpid()), encoding="utf-8")
    os.utime(live_marker, (expired_at, expired_at))

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


def test_submit_needles_for_long_single_paragraph() -> None:
    """A long single-line paragraph yields both head and tail needles."""
    content = (
        "Here is a long prompt that tests how agy handles text when a single "
        "long paragraph overflows the composer viewport and scrolls. "
        "Some technical parameters and instructions are included to ensure "
        "multiple chunks can be sampled across the entire prompt body."
    )
    needles = _mod._submit_needles(content)
    assert len(needles) >= 2
    assert needles[0] == "Here is a long prompt th"
    assert needles[-1] == "the entire prompt body."
    assert _mod._submit_needle(content) == needles[0]


def test_draft_detected_when_single_long_paragraph_scrolled_with_more_lines() -> None:
    """A single long paragraph whose start scrolled out behind '↑ 2 more lines' is detected."""
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    content = (
        "Here is a long prompt that tests how agy handles text when a single "
        "long paragraph overflows the composer viewport and scrolls. "
        "Some technical parameters and instructions are included to ensure "
        "multiple chunks can be sampled across the entire prompt body."
    )
    needles = _mod._submit_needles(content)
    pane = (
        f"{sep}\n"
        f"> ↑ 2 more lines\n"
        f"  multiple chunks can be sampled\n"
        f"{sep}\n"
        f"Gemini 3.8 Flash · high"
    )
    region = _mod._agy_input_region(pane)
    assert all(needle not in region for needle in needles)
    assert _mod._draft_in_input_region(pane, needles[0], baseline, tuple(needles[1:]))
    assert not _mod._draft_in_input_region(pane, needles[0], region, tuple(needles[1:]))


# agy 1.6's mode hints drawn on the prompt row of a fresh composer with no draft.
_AGY_MODE_PLACEHOLDER_ROWS = [
    "Plan mode: research & plan only (shift+tab to cycle)",
    "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
    "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "Best-of-N mode: parallel arms, /model to pick models (shift+tab to cycle)",
]


@pytest.mark.parametrize("placeholder", _AGY_MODE_PLACEHOLDER_ROWS)
def test_mode_placeholder_on_an_unframed_composer_is_an_empty_draft(
    tmp_path: Path, placeholder: str
) -> None:
    """A fresh agy 1.6 composer shows its mode hint on the prompt row; it holds no draft."""
    pane = f"> {placeholder}\n? for shortcuts"

    assert _mod._agy_draft_candidate_lines(_mod._agy_input_box_rows(pane) or "") == []
    assert _mod._pane_with_empty_input_box(tmp_path, _AGY_SOCKET, "main", pane) == pane


@pytest.mark.parametrize("placeholder", _AGY_MODE_PLACEHOLDER_ROWS)
def test_mode_placeholder_in_a_framed_composer_is_an_empty_draft(placeholder: str) -> None:
    """The same hint inside agy's ruled box is still an empty composer."""
    sep = "─" * 60
    pane = f"{sep}\n> {placeholder}\n{sep}\n? for shortcuts"

    assert _mod._agy_draft_candidate_lines(_mod._agy_input_region(pane)) == []


@pytest.mark.parametrize(
    "placeholder",
    [
        "Accept-edits mode: file edits auto-approved (shift+tab...",
        "Plan mode: research & plan only (shift...",
        "Accept-edits mode: file ...",
    ],
    ids=["60-columns", "44-columns", "30-columns"],
)
def test_mode_placeholder_cut_by_a_narrow_pane_is_an_empty_draft(placeholder: str) -> None:
    """agy cuts the hint with ``...`` when the pane is too narrow for it."""
    assert _mod._agy_draft_candidate_lines(f"> {placeholder}") == []


@pytest.mark.parametrize("placeholder", _AGY_MODE_PLACEHOLDER_ROWS)
def test_mode_placeholder_does_not_count_as_a_rendered_paste(placeholder: str) -> None:
    """A paste check never mistakes the composer's hint for the message it typed."""
    pane = f"> {placeholder}\n? for shortcuts"
    baseline = _mod._agy_input_region("> \n? for shortcuts")

    assert not _mod._draft_in_input_region(pane, "Reply with exactly WORKING", baseline)
    assert not _mod._draft_in_input_region(pane, "", baseline)


@pytest.mark.parametrize(
    "placeholder", [*_AGY_MODE_PLACEHOLDER_ROWS, "Accept-edits mode: file edits auto-app..."]
)
def test_fresh_agy_composer_with_mode_placeholder_accepts_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    placeholder: str,
) -> None:
    """Delivery proceeds past the empty-box gate and submits, as on a plain empty composer."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    tui = {"pane": f"> {placeholder}\n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert any("paste-buffer" in cmd for cmd in captured)
    assert captured[-1][-1] == "Enter"


@pytest.mark.parametrize(
    "leftover",
    [
        # A real draft typed after the hint's prompt glyph is still a draft.
        f"> {_AGY_MODE_PLACEHOLDER_ROWS[2]} typed by hand\n? for shortcuts",
        # Only the hint, whole or cut with ``...``, is the placeholder; a lookalike is a draft.
        "> Auto mode: edits & safe commands auto-approved\n? for shortcuts",
        "> Auto mode: edits & safe commands auto-approved (shift+tab)\n? for shortcuts",
        "> Auto mode: my own note about the plan (shift+tab to cycle)\n? for shortcuts",
        "> Plan mode: research the bug...\n? for shortcuts",
        "> Auto mode...\n? for shortcuts",
    ],
)
def test_real_or_lookalike_draft_still_blocks_delivery(
    tmp_path: Path, agy_pane: _FakeAgyPane, _fast_tmux_timeouts: None, leftover: str
) -> None:
    """Only agy's own mode hint, whole or cut, is treated as an empty composer."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = leftover

    with pytest.raises(AgyMessageNotSentError, match="still holds an earlier draft"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)

    assert agy_pane.typed == []


def test_framed_composer_with_a_real_draft_keeps_its_text() -> None:
    """The placeholder exemption leaves an ordinary framed draft as a candidate."""
    sep = "─" * 60
    region = _mod._agy_input_region(f"{sep}\n> hello there\n{sep}\n? for shortcuts")

    assert _mod._agy_draft_candidate_lines(region) == ["hello there"]
