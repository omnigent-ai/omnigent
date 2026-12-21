"""Tests for typing Claude Code's inline ``/mcp`` commands and reading their outcome."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.harnesses.claude_native import mcp_controls
from omnigent.harnesses.claude_native.mcp_controls import (
    McpCommandUnconfirmed,
    McpServerNameInvalid,
    claude_project_config_key,
    find_mcp_command_reply,
    read_disabled_mcp_servers,
    record_mcp_launch_context,
    run_mcp_command,
    validate_mcp_server_name,
)


def _command_record(
    arguments: str, *, system: bool = False, timestamp: str = "2026-05-27T22:53:13.245Z"
) -> dict[str, Any]:
    content = (
        "<command-name>/mcp</command-name>\n            <command-message>mcp</command-message>\n"
        f"            <command-args>{arguments}</command-args>"
    )
    if system:
        return {
            "type": "system",
            "subtype": "local_command",
            "content": content,
            "timestamp": timestamp,
        }
    return {
        "type": "user",
        "message": {"role": "user", "content": content},
        "timestamp": timestamp,
    }


def _stdout_record(text: str, *, system: bool = False) -> dict[str, Any]:
    content = f"<local-command-stdout>{text}</local-command-stdout>"
    if system:
        return {"type": "system", "subtype": "local_command", "content": content}
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": content}]},
    }


def _append(path: Path, *records: dict[str, Any]) -> None:
    # Like Claude Code's JSON.stringify, keep non-ASCII text (e.g. U+2028) unescaped.
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("system", [False, True], ids=["user-records", "system-records"])
def test_find_reply_matches_only_the_command_typed_after_the_offset(
    tmp_path: Path, system: bool
) -> None:
    transcript = tmp_path / "session.jsonl"
    _append(
        transcript,
        _command_record("disable docs", system=system),
        _stdout_record('MCP server "docs" disabled', system=system),
    )
    offset = transcript.stat().st_size
    assert find_mcp_command_reply(transcript, "disable docs", offset=offset) is None

    _append(
        transcript,
        {"type": "user", "message": {"role": "user", "content": "unrelated"}},
        _command_record("disable docs-extra", system=system),
        _stdout_record('MCP server "docs-extra" disabled', system=system),
    )
    assert find_mcp_command_reply(transcript, "disable docs", offset=offset) is None

    # A reply after another command belongs to that command.
    _append(
        transcript,
        _command_record("disable docs", system=system),
        _command_record("reconnect search", system=system),
        _stdout_record("Successfully reconnected to search", system=system),
    )
    assert find_mcp_command_reply(transcript, "disable docs", offset=offset) is None

    _append(transcript, _command_record("disable docs", system=system), "not a record")  # type: ignore[arg-type]
    with transcript.open("ab") as handle:
        handle.write(b'{"type": "user", \xff truncated\n')
    # JSON.stringify leaves these line separators raw, so only "\n" ends a record.
    _append(transcript, _stdout_record('MCP server "docs" not found\u2028\u0085', system=system))
    reply = find_mcp_command_reply(transcript, "disable docs", offset=offset)
    assert reply is not None
    assert (reply.text, reply.unknown_server, reply.reconnected) == (
        'MCP server "docs" not found',
        True,
        False,
    )
    assert find_mcp_command_reply(tmp_path / "missing.jsonl", "disable docs", offset=0) is None


def test_find_reply_without_a_baseline_ignores_commands_recorded_before_it_was_typed(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "session.jsonl"
    _append(
        transcript,
        _command_record("disable docs", timestamp="2026-05-27T22:50:00.000Z"),
        _stdout_record('MCP server "docs" disabled'),
    )
    typed_at = 1779922393.0  # 2026-05-27T22:53:13Z
    assert (
        find_mcp_command_reply(transcript, "disable docs", offset=0, not_before=typed_at) is None
    )

    _append(
        transcript,
        _command_record("disable docs", timestamp="2026-05-27T22:53:13.500Z"),
        _stdout_record('MCP server "docs" not found'),
    )
    reply = find_mcp_command_reply(transcript, "disable docs", offset=0, not_before=typed_at)
    assert reply is not None and reply.unknown_server


@pytest.mark.parametrize("name", ["", " docs", "docs ", "do\ncs", "do\x1bcs", "x" * 257])
def test_unsafe_server_names_are_refused(name: str) -> None:
    with pytest.raises(McpServerNameInvalid):
        validate_mcp_server_name(name)


def test_server_names_with_plugin_prefix_and_spaces_are_typed_verbatim() -> None:
    assert validate_mcp_server_name("plugin:tools:docs") == "plugin:tools:docs"
    assert validate_mcp_server_name("team docs") == "team docs"


def _git_checkout(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return root


def _linked_worktree(main: Path, worktree: Path) -> Path:
    git_dir = main / ".git" / "worktrees" / worktree.name
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    (git_dir / "gitdir").write_text(f"{worktree / '.git'}\n")
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
    return worktree


def test_project_key_is_the_canonical_git_root_else_the_directory(tmp_path: Path) -> None:
    main = _git_checkout(tmp_path / "repo")
    (main / "sub").mkdir()
    worktree = _linked_worktree(main, tmp_path / "repo-worktrees" / "feature")
    plain = tmp_path / "plain"
    plain.mkdir()

    assert claude_project_config_key(main / "sub") == str(main.resolve())
    assert claude_project_config_key(worktree) == str(main.resolve())
    assert claude_project_config_key(plain) == str(plain.resolve())


def test_disabled_servers_are_read_for_the_launch_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workspace = _git_checkout(tmp_path / "repo") / "sub"
    workspace.mkdir()
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    # No launch context: the state is unknown, not empty.
    assert read_disabled_mcp_servers(bridge_dir) is None

    # CLAUDE_CONFIG_DIR is the launch's, not this process's.
    config_dir = tmp_path / "claude-config"
    record_mcp_launch_context(
        bridge_dir, cwd=workspace, env={"HOME": str(home), "CLAUDE_CONFIG_DIR": str(config_dir)}
    )
    assert read_disabled_mcp_servers(bridge_dir) == frozenset()

    config_dir.mkdir()
    config = config_dir / ".claude.json"
    config.write_text(
        json.dumps(
            {
                "projects": {
                    str((tmp_path / "repo").resolve()): {
                        "disabledMcpServers": ["docs", "plugin:tools:search", 3]
                    },
                    str(workspace.resolve()): {"disabledMcpServers": ["elsewhere"]},
                }
            }
        )
    )
    assert read_disabled_mcp_servers(bridge_dir) == {"docs", "plugin:tools:search"}

    config.write_text("{not json")
    assert read_disabled_mcp_servers(bridge_dir) is None


def _bridge_with_transcript(tmp_path: Path) -> tuple[Path, Path]:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    transcript = tmp_path / "session.jsonl"
    _append(transcript, _command_record("disable docs"), _stdout_record("earlier"))
    (bridge_dir / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    return bridge_dir, transcript


def test_run_mcp_command_types_the_inline_command_and_returns_claudes_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, transcript = _bridge_with_transcript(tmp_path)
    typed: list[dict[str, Any]] = []

    def fake_inject(target: Path, **kwargs: Any) -> None:
        assert target == bridge_dir
        typed.append(kwargs)
        _append(
            transcript,
            _command_record("reconnect docs"),
            _stdout_record("Successfully reconnected to docs"),
        )

    monkeypatch.setattr(mcp_controls, "inject_slash_command", fake_inject)
    reply = run_mcp_command(
        bridge_dir, "reconnect", "docs", reply_timeout_s=2.0, ready_timeout_s=1.0
    )
    assert reply.reconnected
    assert [call["command"] for call in typed] == ["/mcp reconnect docs"]
    assert typed[0]["ready_timeout_s"] == 1.0


def test_run_mcp_command_without_a_recorded_reply_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, _transcript = _bridge_with_transcript(tmp_path)
    typed: list[str] = []
    monkeypatch.setattr(
        mcp_controls,
        "inject_slash_command",
        lambda _dir, **kwargs: typed.append(kwargs["command"]),
    )
    monkeypatch.setattr(mcp_controls, "_RESULT_POLL_S", 0.01)
    # The earlier identical command must not count as this one's reply.
    with pytest.raises(McpCommandUnconfirmed):
        run_mcp_command(bridge_dir, "disable", "docs", reply_timeout_s=0.05, ready_timeout_s=1.0)
    assert typed == ["/mcp disable docs"]

    with pytest.raises(McpServerNameInvalid):
        run_mcp_command(bridge_dir, "disable", "do\ncs", reply_timeout_s=0.05, ready_timeout_s=1.0)
    assert typed == ["/mcp disable docs"]


def test_run_mcp_command_on_a_transcript_reported_late_skips_its_older_identical_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    transcript = tmp_path / "resumed.jsonl"
    clock = [1779922393.0]
    monkeypatch.setattr(
        mcp_controls,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep),
    )
    _append(
        transcript,
        _command_record("disable docs", timestamp="2026-05-27T22:53:12.500Z"),
        _stdout_record("from an earlier run"),
    )

    def fake_inject(_target: Path, **kwargs: Any) -> None:
        # An identical command arrives while the input box is becoming ready.
        _append(
            transcript,
            _command_record("disable docs", timestamp="2026-05-27T22:53:13.400Z"),
            _stdout_record("from before submission"),
            _command_record("disable docs", timestamp="2026-05-27T22:53:13.500Z"),
            _stdout_record("at the boundary"),
        )
        clock[0] = 1779922393.5
        if kwargs.get("before_input") is not None:
            kwargs["before_input"]()
        (bridge_dir / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))

    monkeypatch.setattr(mcp_controls, "inject_slash_command", fake_inject)
    monkeypatch.setattr(mcp_controls, "_RESULT_POLL_S", 0.01)
    with pytest.raises(McpCommandUnconfirmed):
        run_mcp_command(bridge_dir, "disable", "docs", reply_timeout_s=0.05, ready_timeout_s=1.0)

    (bridge_dir / "state.json").unlink()

    def fake_inject_with_reply(target: Path, **kwargs: Any) -> None:
        fake_inject(target, **kwargs)
        _append(
            transcript,
            _command_record("disable docs", timestamp="2026-05-27T22:53:14.000Z"),
            _stdout_record('MCP server "docs" disabled'),
        )

    clock[0] = 1779922393.0
    monkeypatch.setattr(mcp_controls, "inject_slash_command", fake_inject_with_reply)
    reply = run_mcp_command(
        bridge_dir, "disable", "docs", reply_timeout_s=2.0, ready_timeout_s=1.0
    )
    assert reply.text == 'MCP server "docs" disabled'

    # A known path with a missing file also needs the timestamp boundary.
    transcript.unlink()
    (bridge_dir / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    clock[0] = 1779922393.0
    reply = run_mcp_command(
        bridge_dir, "disable", "docs", reply_timeout_s=2.0, ready_timeout_s=1.0
    )
    assert reply.text == 'MCP server "docs" disabled'

    transcript.unlink()
    (bridge_dir / "state.json").unlink()
    monkeypatch.setattr(
        mcp_controls, "inject_slash_command", lambda _target, **kw: kw["before_input"]()
    )
    with pytest.raises(McpCommandUnconfirmed):
        run_mcp_command(bridge_dir, "disable", "docs", reply_timeout_s=0.05, ready_timeout_s=1.0)


def test_run_mcp_command_polls_for_transcript_published_after_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    transcript = tmp_path / "session.jsonl"
    monkeypatch.setattr(
        mcp_controls,
        "time",
        SimpleNamespace(time=lambda: 1779922393.0, monotonic=time.monotonic, sleep=time.sleep),
    )
    original_read = mcp_controls.read_transcript_path
    reads = 0

    def delayed_discovery(path: Path) -> Path | None:
        nonlocal reads
        reads += 1
        if reads == 3:
            (bridge_dir / "state.json").write_text(
                json.dumps({"transcript_path": str(transcript)})
            )
        return original_read(path)

    def fake_inject(_target: Path, **kwargs: Any) -> None:
        kwargs["before_input"]()
        _append(
            transcript,
            _command_record("reconnect docs"),
            _stdout_record("Successfully reconnected to docs"),
        )

    # Simulate a hook publishing the transcript after the injector returns.
    monkeypatch.setattr(mcp_controls, "read_transcript_path", delayed_discovery)
    monkeypatch.setattr(mcp_controls, "inject_slash_command", fake_inject)
    monkeypatch.setattr(mcp_controls, "_RESULT_POLL_S", 0.01)
    reply = run_mcp_command(
        bridge_dir, "reconnect", "docs", reply_timeout_s=1.0, ready_timeout_s=1.0
    )
    assert reply.reconnected
    assert reads >= 3
