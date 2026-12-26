"""Unit tests for :mod:`omnigent.harnesses.cursor_native.bridge` composer handling.

Focused on the leftover-draft clear (:func:`_clear_composer`) and its use by
:func:`inject_user_message`. cursor-agent restores the interrupted prompt into
the composer when a turn is cancelled (web-UI Stop -> ``inject_interrupt`` sends
``Escape``), and its input widget ignores the readline ``C-a``/``C-k`` keys the
clear used to send — so the leftover survived and prepended the next message.
The clear now floods ``Backspace`` until the pane stops changing.

Also covers the pane-liveness guard (:func:`_session_alive`) that fronts every
injection: the pane is retained after cursor-agent exits, so liveness must come
from ``#{pane_dead}``, not from the tmux session still existing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click
import pytest

from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.cursor_native.bridge import write_tmux_target

_SOCK = "/tmp/example/cursor.sock"
_TARGET = "cursor:0.0"


class _FakeCompleted:
    """Minimal stand-in for ``subprocess.CompletedProcess``."""

    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _install_fake_tmux(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pane_captures: list[str],
    pane_dead: bool = False,
) -> list[list[str]]:
    """Patch ``subprocess.run`` so tmux is mocked.

    ``send-keys`` calls are recorded (and returned). ``capture-pane`` calls pop
    the next value from *pane_captures* (the last value repeats once exhausted,
    modelling a composer that has settled). ``display-message`` reports a live
    pane unless *pane_dead* models a pane retained after cursor-agent exited.

    :returns: The list that accumulates every tmux argv invoked.
    """
    captured: list[list[str]] = []
    remaining = list(pane_captures)

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        captured.append(cmd)
        if "capture-pane" in cmd:
            value = remaining.pop(0) if len(remaining) > 1 else (remaining[0] if remaining else "")
            return _FakeCompleted(stdout=value)
        if "display-message" in cmd:
            return _FakeCompleted(stdout="1\n" if pane_dead else "0\n")
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    return captured


def _send_keys_calls(captured: list[list[str]]) -> list[list[str]]:
    """The send-keys argv tails (everything after ``send-keys``)."""
    return [cmd[cmd.index("send-keys") + 1 :] for cmd in captured if "send-keys" in cmd]


def test_clear_composer_floods_backspace_until_pane_stable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clear sends End, then Backspace bursts, stopping once the pane settles.

    Two distinct captures (draft shrinking) then a repeat (empty) means three
    bursts: the third sees no change and returns. It must never send the old
    ``C-a``/``C-k`` keys, which cursor-agent's composer ignores.
    """
    # previous=capture#1 (draft); round1 sees #2 (empty, changed -> continue);
    # round2 sees #3 (empty, unchanged -> stop).
    captured = _install_fake_tmux(
        monkeypatch,
        pane_captures=["draft-content", "empty", "empty"],
    )

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    tails = _send_keys_calls(captured)
    # End once, then one Backspace burst per round until stable.
    assert tails[0] == ["-t", _TARGET, "End"]
    bursts = [t for t in tails if "BSpace" in t]
    assert all(
        t == ["-t", _TARGET, "-N", str(cursor_native_bridge._COMPOSER_CLEAR_CHUNK), "BSpace"]
        for t in bursts
    )
    assert len(bursts) == 2, f"expected to stop once the pane stabilized; got {len(bursts)}"
    # The removed, ineffective readline clears must not come back.
    assert not any("C-a" in t or "C-k" in t for t in tails)


def test_clear_composer_terminates_on_empty_composer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-empty composer settles immediately (one harmless burst).

    A burst on empty input is a no-op (unlike ``C-c``, which would arm exit), so
    the clear is safe to run before every injection. The pane never changes, so
    the first burst's capture matches and the loop returns at once — never
    reaching the round cap.
    """
    captured = _install_fake_tmux(monkeypatch, pane_captures=["idle-placeholder"])

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    bursts = [t for t in _send_keys_calls(captured) if "BSpace" in t]
    assert len(bursts) == 1, "empty composer should settle after a single burst"


def test_clear_composer_is_bounded_when_pane_never_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane that keeps changing is bounded by the round cap, not infinite."""

    counter = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        if "capture-pane" in cmd:
            counter["n"] += 1
            return _FakeCompleted(stdout=f"ever-changing-{counter['n']}")
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    # One capture seeds `previous`, then one per round up to the cap.
    assert counter["n"] == cursor_native_bridge._COMPOSER_CLEAR_MAX_ROUNDS + 1


def test_inject_user_message_clears_before_pasting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leftover-draft clear runs before the paste, so it can't survive it.

    Regression for the reported bug: pressing Stop left the previous message in
    the composer, which then prepended (blocked) the next web-UI message. The
    Backspace flood must precede ``load-buffer``/``paste-buffer``.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path(_SOCK),
        tmux_target=_TARGET,
    )
    # Pane always reports an idle marker: _settle_pane returns immediately, the
    # clear settles at once, and the paste-commit poll sees the needle.
    captured = _install_fake_tmux(monkeypatch, pane_captures=["Add a follow-up hello marker"])
    # Avoid real sleeps in the paste-commit settle.
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

    cursor_native_bridge.inject_user_message(bridge_dir, content="hello marker")

    first_backspace = next(
        i for i, cmd in enumerate(captured) if "send-keys" in cmd and "BSpace" in cmd
    )
    first_paste = next(i for i, cmd in enumerate(captured) if "paste-buffer" in cmd)
    assert first_backspace < first_paste, "draft must be cleared before the new paste"
    # The old ineffective readline clear is gone.
    assert not any("C-a" in cmd or "C-k" in cmd for cmd in captured)
    # Submit still happens last.
    assert any("send-keys" in cmd and "Enter" in cmd for cmd in captured)


# Idle marker so _settle_pane returns and _clear_composer settles at once.
_IDLE = "Add a follow-up"


def _prepare_bridge(tmp_path: Path) -> Path:
    """Write a tmux target so ``_wait_for_tmux_info`` resolves in-process."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    return bridge_dir


@pytest.mark.parametrize(
    ("probe_result", "alive"),
    [
        pytest.param(_FakeCompleted(stdout="0\n"), True, id="live-pane"),
        pytest.param(_FakeCompleted(stdout="1\n"), False, id="retained-dead-pane"),
        pytest.param(_FakeCompleted(stdout="", returncode=1), False, id="no-server"),
        pytest.param(_FakeCompleted(stdout=""), False, id="blank-probe-output"),
    ],
)
def test_session_alive_reads_pane_dead_not_session_existence(
    monkeypatch: pytest.MonkeyPatch, probe_result: _FakeCompleted, alive: bool
) -> None:
    """Liveness comes from ``#{pane_dead}``; a retained dead pane is not alive."""
    probes: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        probes.append(cmd)
        return probe_result

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert cursor_native_bridge._session_alive(_SOCK, _TARGET) is alive
    assert probes == [
        ["tmux", "-S", _SOCK, "display-message", "-p", "-t", _TARGET, "#{pane_dead}"]
    ]


def test_session_alive_fails_closed_when_probe_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        raise subprocess.TimeoutExpired(cmd, 10.0)

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert cursor_native_bridge._session_alive(_SOCK, _TARGET) is False


def test_inject_user_message_fails_fast_on_retained_dead_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane kept after cursor-agent exited must reject the message, not eat it.

    The tmux session still exists, so a session-existence check would let the
    paste proceed into a pane nobody reads; the guard must raise before any
    paste is attempted.
    """
    bridge_dir = _prepare_bridge(tmp_path)
    captured = _install_fake_tmux(
        monkeypatch, pane_captures=["Pane is dead (status 137)"], pane_dead=True
    )
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

    with pytest.raises(RuntimeError, match="no longer running"):
        cursor_native_bridge.inject_user_message(bridge_dir, content="hello", timeout_s=0.01)

    assert not any("load-buffer" in cmd or "paste-buffer" in cmd for cmd in captured)


class TestInjectModelGate:
    """``inject_model_command`` must gate Enter on the picker's filter result.

    Regression for the reviewer-flagged bug: the readiness check used
    ``model in pane``, which is satisfied instantly by the echoed
    ``/model <id>`` composer text and never confirms a match landed — so an
    unavailable id would press Enter against "No matches" and mis-select.
    """

    @pytest.mark.parametrize(
        ("model", "display_name", "pane"),
        [
            ("gpt-5.2", "GPT-5.2", f'{_IDLE}\nModels matching "gpt-5.2"\n →  GPT-5.2   High'),
            (
                "gemini-4-neon",
                "Gemini 4 Neon",
                f"{_IDLE}\n  → /model gemini-4-neon\n"
                ' Models matching "gemini-4-neon"\n'
                " →  Gemini 4 Neon            300K High (Tab to modify)",
            ),
        ],
        ids=["picker-only", "composer-arrow-above-picker"],
    )
    def test_presses_enter_when_picker_matches(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model: str,
        display_name: str,
        pane: str,
    ) -> None:
        """A landed filter ("Models matching") commits the selection with Enter."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: pytest.fail("cached display name must avoid a second CLI listing"),
        )
        captured = _install_fake_tmux(monkeypatch, pane_captures=[pane])
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        cursor_native_bridge.inject_model_command(
            bridge_dir,
            model=model,
            expected_display_name=display_name,
        )

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "-l", f"/model {model}"] in tails  # the filter command
        assert ["-t", _TARGET, "Enter"] in tails  # selection committed
        assert ["-t", _TARGET, "Escape"] not in tails  # no dismiss on a real match

    def test_missing_cli_catalog_raises_clean_runtime_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cold switch without cursor-agent degrades through the runner's handled error path."""

        def _missing_cli() -> list[dict[str, object]]:
            raise click.ClickException("cursor-agent missing")

        monkeypatch.setattr(cursor_native_bridge, "_live_cursor_model_options", _missing_cli)

        with pytest.raises(RuntimeError, match="could not verify the live model catalog") as error:
            cursor_native_bridge.inject_model_command(tmp_path, model="gpt-5.2")

        assert isinstance(error.value.__cause__, click.ClickException)

    def test_raises_without_enter_on_no_match(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ "No matches" fails loudly, dismisses the picker, and never presses Enter."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "bogus-model", "displayName": "Bogus Model"}],
        )
        captured = _install_fake_tmux(
            monkeypatch, pane_captures=[f"{_IDLE}\n → /model bogus-model\n    No matches"]
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="not available"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="bogus-model")

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "Enter"] not in tails  # wrong/no selection never committed
        assert ["-t", _TARGET, "Escape"] in tails  # picker dismissed

    def test_echoed_command_alone_does_not_satisfy_the_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The id in the echoed composer line (no header) is still treated as no-match.

        The pane contains the typed ``/model gpt-5.2`` — a naive ``model in
        pane`` check would pass — but with a "No matches" result and no "Models
        matching" header the gate must refuse to press Enter.
        """
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "gpt-5.2", "displayName": "GPT-5.2"}],
        )
        captured = _install_fake_tmux(
            monkeypatch, pane_captures=[f"{_IDLE}\n → /model gpt-5.2\n    No matches"]
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="not available"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="gpt-5.2")

        assert ["-t", _TARGET, "Enter"] not in _send_keys_calls(captured)

    def test_rejects_fuzzy_match_for_a_different_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fuzzy top result cannot silently select a different catalog row."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "requested-model", "displayName": "Requested Model"}],
        )
        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=[
                f'{_IDLE}\nModels matching "requested-model"\n →  Different Model   High'
            ],
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="exact picker row"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="requested-model")

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "Enter"] not in tails
        assert ["-t", _TARGET, "Escape"] in tails


@pytest.mark.parametrize(
    ("row", "display_name", "expected"),
    [
        ("Provider Model", "Provider Model", True),
        ("Provider Model   High", "Provider Model", True),
        ("Provider Modelish High", "Provider Model", False),
        ("Other Provider Model", "Provider Model", False),
    ],
)
def test_picker_row_matches_complete_display_label(
    row: str,
    display_name: str,
    expected: bool,
) -> None:
    """Variant suffixes are allowed, but longer-name prefixes are not."""
    assert cursor_native_bridge._picker_row_matches_display(row, display_name) is expected


@pytest.mark.parametrize(
    ("pane", "expected"),
    [
        ("→ /model model-a\n →  Model A   High", None),
        ('→ /model model-a\nModels matching "model-a"\n   Model A', None),
        ('→ /model model-a\nModels matching "model-a"\n →  Model A   High', "Model A   High"),
        (
            'Models matching "model-a"\n →  Model A\nModels matching "model-b"\n →  Model B',
            "Model B",
        ),
    ],
    ids=["no-header", "no-highlight-below-header", "composer-above-header", "last-header-wins"],
)
def test_picker_highlighted_row_reads_below_the_last_header(
    pane: str, expected: str | None
) -> None:
    """Only a highlighted row under the latest picker header counts."""
    assert cursor_native_bridge._picker_highlighted_row(pane) == expected


class TestHooksConfig:
    """The ``hooks.json`` that registers cursor's per-turn usage ``stop`` hook."""

    def test_build_hooks_config_shape(self) -> None:
        cfg = cursor_native_bridge.build_hooks_config(
            Path("/tmp/bridge"), python_executable="/usr/bin/python3"
        )
        assert cfg["version"] == 1
        hooks = cfg["hooks"]["stop"]
        assert len(hooks) == 1
        command = hooks[0]["command"]
        # The recorder is invoked isolated (-I) on the usage module, with the
        # absolute bridge dir baked in so it writes where the forwarder reads.
        assert "-I" in command
        assert "omnigent.harnesses.cursor_native.usage" in command
        assert "record-usage" in command
        assert "/tmp/bridge" in command
        assert command.startswith("/usr/bin/python3")

    def test_build_hooks_config_quotes_spaced_paths(self) -> None:
        cfg = cursor_native_bridge.build_hooks_config(
            Path("/tmp/dir with space"), python_executable="/usr/bin/python3"
        )
        command = cfg["hooks"]["stop"][0]["command"]
        # A shell-quoted path keeps the spaced bridge dir a single argv token.
        assert "'/tmp/dir with space'" in command

    def test_write_hooks_config_writes_project_scoped_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        workspace.mkdir()
        bridge_dir = tmp_path / "bridge"
        path = cursor_native_bridge.write_hooks_config(workspace, bridge_dir)
        assert path == workspace / ".cursor" / "hooks.json"
        payload = json.loads(path.read_text())
        assert payload["hooks"]["stop"][0]["command"].endswith(str(bridge_dir))
        # No leftover temp file from the atomic write.
        assert not (workspace / ".cursor" / "hooks.json.tmp").exists()

    def test_write_hooks_config_preserves_existing_hooks(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        path = cursor_dir / "hooks.json"
        pre_existing = {
            "version": 1,
            "hooks": {
                "preToolUse": [{"command": "./scripts/pre-tool-guard.sh"}],
                "stop": [{"command": "./scripts/notify-done.sh"}],
            },
        }
        path.write_text(json.dumps(pre_existing), encoding="utf-8")

        cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        # The workspace's own hooks survive the launch write...
        assert payload["hooks"]["preToolUse"] == [{"command": "./scripts/pre-tool-guard.sh"}]
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert "./scripts/notify-done.sh" in stop_commands
        # ...and Omnigent's usage stop hook is registered alongside them.
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_hooks_config_replaces_stale_usage_hook(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        workspace.mkdir()
        cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge-old")
        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge-new")

        payload = json.loads(path.read_text())
        usage_commands = [
            entry["command"]
            for entry in payload["hooks"]["stop"]
            if "omnigent.harnesses.cursor_native.usage" in entry["command"]
        ]
        # Relaunching must not accumulate recorders pointing at dead bridge dirs.
        assert len(usage_commands) == 1
        assert usage_commands[0].endswith(str(tmp_path / "bridge-new"))

    def test_write_hooks_config_tolerates_malformed_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        (cursor_dir / "hooks.json").write_text("{not json", encoding="utf-8")

        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert payload["version"] == 1
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_hooks_config_tolerates_invalid_utf8_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        # Invalid UTF-8 must not crash the launch: reading it raises
        # UnicodeDecodeError (a ValueError, not a JSONDecodeError), which the
        # shared tolerant loader must swallow.
        (cursor_dir / "hooks.json").write_bytes(b'\xff\xfe{"hooks": {}}')

        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert payload["version"] == 1
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_mcp_config_tolerates_invalid_utf8_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        # Stub the bridge-token write and Cursor CLI plumbing: this test only
        # exercises the mcp.json read-merge-write path.
        monkeypatch.setattr(cursor_native_bridge, "write_mcp_bridge_config", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "enable_mcp_for_workspace", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "allow_mcp_tools_in_cli_config", lambda: None)
        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        # The sibling mcp.json writer shares the decode policy: invalid UTF-8
        # must not crash the launch either.
        (cursor_dir / "mcp.json").write_bytes(b'\xff\xfe{"mcpServers": {}}')

        path = cursor_native_bridge.write_mcp_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert "omnigent" in payload["mcpServers"]

    def test_mcp_config_auto_approves_self_compaction(self, tmp_path: Path) -> None:
        config = cursor_native_bridge.build_mcp_config(tmp_path / "bridge")

        assert "sys_session_compact" in config["mcpServers"]["omnigent"]["autoApprove"]


class TestMcpBridgeConfigSecureDir:
    """``bridge.json`` holds a relay bearer token, so its tree must be owner-only."""

    @staticmethod
    def _bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        """Point the bridge root at a production-shaped tree under ``tmp_path``.

        ``_ensure_secure_bridge_dir`` anchors the ancestor walk at the uid-scoped
        dir's parent, so mirror ``<trusted>/omnigent-<uid>/cursor-native/<digest>``.
        """
        uid_dir = tmp_path / "omnigent-test"
        monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", uid_dir / "cursor-native")
        return uid_dir, cursor_native_bridge.bridge_dir_for_session_id("sess")

    def test_writes_token_under_owner_only_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The happy path still mints and persists the relay token."""
        import json

        _, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        cursor_native_bridge.write_mcp_bridge_config(bridge_dir)

        token = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))["token"]
        assert isinstance(token, str) and token

    def test_rejects_symlinked_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A symlinked bridge-tree ancestor is refused — the token is never written.

        On a shared host the sticky bit on ``/tmp`` blocks deletion, not creation,
        so another local user can pre-create the uid-scoped dir as a symlink and
        capture the relay token. Writing must fail loudly instead.
        """
        uid_dir, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        elsewhere = tmp_path / "attacker"
        elsewhere.mkdir()
        uid_dir.symlink_to(elsewhere, target_is_directory=True)

        with pytest.raises(RuntimeError, match="is a symlink"):
            cursor_native_bridge.write_mcp_bridge_config(bridge_dir)
        # No token leaked into the attacker-controlled destination.
        assert not (elsewhere / "cursor-native").exists()
        assert not (bridge_dir / "bridge.json").exists()

    def test_rejects_foreign_owned_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pre-existing world-writable ancestor owned by another uid is refused.

        Models the attacker pre-creating ``$TMPDIR/omnigent-<uid>`` as a 0o777
        directory they own: the ancestor walk must reject it rather than write the
        token into a tree somebody else controls.
        """
        import os

        if not hasattr(os, "getuid"):
            pytest.skip("POSIX uid ownership checks are unavailable on this platform")

        uid_dir, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        uid_dir.mkdir(parents=True)
        uid_dir.chmod(0o777)
        # The dir belongs to the real uid, so pretend we are somebody else.
        monkeypatch.setattr(os, "getuid", lambda: os.stat(uid_dir).st_uid + 1)

        with pytest.raises(RuntimeError, match="owned by uid"):
            cursor_native_bridge.write_mcp_bridge_config(bridge_dir)
        assert not (bridge_dir / "bridge.json").exists()
