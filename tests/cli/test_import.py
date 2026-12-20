"""Tests for the top-level ``omnigent import`` command."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import httpx
import pytest
import respx
from click.testing import CliRunner

from omnigent.cli import _CLICK_SUBCOMMANDS, cli
from omnigent.harnesses.opencode_native.app_server import OpenCodeCliNotFoundError
from omnigent.harnesses.opencode_native.client import OpenCodeSession
from tests._helpers.codex_rollout import CodexRollout, codex_message

_BASE = "http://localhost:6767"


@pytest.fixture(autouse=True)
def _isolate_harness_homes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI reads harness history under $HOME; ambient overrides must not redirect it."""
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "QWEN_HOME", "PI_CODING_AGENT_DIR"):
        monkeypatch.delenv(name, raising=False)


def _write_claude_transcript(
    home: Path,
    session_id: str,
    *,
    text: str,
    modified_at: int | None = None,
    uuid_value: str = "user-1",
) -> Path:
    """Create one minimal parent transcript under a fake Claude home."""
    transcript = home / ".claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": uuid_value,
                "cwd": "/repo",
                "message": {"role": "user", "content": text},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    if modified_at is not None:
        os.utime(transcript, (modified_at, modified_at))
    return transcript


@respx.mock
def test_import_command_loads_local_session_and_posts_normalized_items(tmp_path: Path) -> None:
    """The CLI reads local history and submits only Omnigent item shapes."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript(tmp_path, session_id, text="inspect TODO.md")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_imported", "status": "imported", "item_count": 1},
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert "import" in _CLICK_SUBCOMMANDS
    # The output surfaces the session's browser URL, not the bare id, so the
    # user can open the import straight into the web (resume picker).
    assert f"{_BASE}/c/conv_imported" in result.output
    request = route.calls.last.request
    payload = json.loads(request.content)
    assert payload == {
        "source": "claude",
        "external_session_id": session_id,
        "workspace": "/repo",
        "title": None,
        "archived": False,
        "force": False,
        "items": [
            {
                "type": "message",
                "response_id": "resp_claude_c6c289e49e9c05b2145860387b73bcb1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "inspect TODO.md"}],
                },
            }
        ],
    }


@respx.mock
def test_import_command_marks_a_codex_archived_thread_as_archived(tmp_path: Path) -> None:
    """A thread Codex archived (its rollout under archived_sessions/) posts ``archived: true``."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = CodexRollout(session_id, cwd="/repo")
    rollout.append("response_item", codex_message("user", "inspect TODO.md"))
    rollout.write(
        tmp_path
        / ".codex"
        / "archived_sessions"
        / f"rollout-2026-10-02T09-00-00-{session_id}.jsonl"
    )
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_imported", "status": "imported", "item_count": 1},
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "codex", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content)["archived"] is True


_FRONT_DOOR_REJECTION = (
    "Server received a request which exceeds maximum allowed content length. "
    "RequestSize(bytes): 33967957, Limit(bytes): 33554432"
)


@pytest.mark.parametrize(
    ("rejection", "compacted", "retried"),
    [
        (
            httpx.Response(
                400, json={"error_code": "BAD_REQUEST", "message": _FRONT_DOOR_REJECTION}
            ),
            True,
            True,
        ),
        (httpx.Response(413, text="Request Entity Too Large"), True, True),
        (httpx.Response(400, json={"error": {"message": "invalid transcript"}}), True, False),
        (httpx.Response(413, text="Request Entity Too Large"), False, False),
    ],
    ids=["front-door-cap", "http-413", "other-error", "too-large-without-compaction"],
)
@respx.mock
def test_import_command_retries_from_the_last_compaction_when_rejected_as_too_large(
    tmp_path: Path, rejection: httpx.Response, compacted: bool, retried: bool
) -> None:
    """A body a deployment refuses as too large is resent from the last compaction onward.

    Other errors, and a session with no compaction to trim to, fail as before.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = CodexRollout(session_id, cwd="/repo")
    rollout.turn(1, "before compaction", "answer 1")
    if compacted:
        rollout.append(
            "compacted",
            {"message": "summary", "replacement_history": [codex_message("user", "summary")]},
        )
    rollout.turn(2, "after compaction", "answer 2")
    rollout.write(
        tmp_path / ".codex" / "sessions" / "2026" / "10" / "02" / f"rollout-x-{session_id}.jsonl"
    )
    route = respx.post(f"{_BASE}/v1/imports").mock(
        side_effect=[
            rejection,
            httpx.Response(
                201, json={"session_id": "conv_imported", "status": "imported", "item_count": 3}
            ),
        ]
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "codex", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert len(route.calls) == (2 if retried else 1)
    first = json.loads(route.calls[0].request.content)["items"]
    assert len(first) == (5 if compacted else 4)
    if not retried:
        assert result.exit_code == 1, result.output
        assert f"Import failed ({rejection.status_code})" in result.output
        return
    assert result.exit_code == 0, result.output
    assert "only its history from the last compaction onward" in result.output
    resent = json.loads(route.calls[1].request.content)
    assert [item["type"] for item in resent["items"]] == ["compaction", "message", "message"]
    assert resent["external_session_id"] == session_id


@pytest.mark.parametrize("batch", [False, True], ids=["session", "batch"])
@respx.mock
def test_import_command_notes_a_session_cut_to_fit_the_import_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """A thread the loader cuts to fit the item cap gets the same note as a refused body."""
    from omnigent.session_import import local as local_import

    monkeypatch.setattr(local_import, "MAX_IMPORT_ITEMS", 4)
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    rollout = CodexRollout(session_id, cwd="/repo")
    rollout.turn(1, "before compaction", "answer 1")
    rollout.append(
        "compacted",
        {"message": "summary", "replacement_history": [codex_message("user", "summary")]},
    )
    rollout.turn(2, "after compaction", "answer 2")
    rollout.write(
        tmp_path / ".codex" / "sessions" / "2026" / "10" / "02" / f"rollout-x-{session_id}.jsonl"
    )
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201, json={"session_id": "conv_cut", "status": "imported", "item_count": 3}
        )
    )

    selector = ["--last", "1"] if batch else ["--session", session_id]

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "codex", *selector],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert "only its history from the last compaction onward" in result.output
    posted = json.loads(route.calls.last.request.content)["items"]
    assert [item["type"] for item in posted] == ["compaction", "message", "message"]


@pytest.mark.parametrize("large", [True, False], ids=["over-2-mb", "small"])
@respx.mock
def test_import_command_notes_a_claude_session_cut_at_its_last_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, large: bool
) -> None:
    """A Claude transcript trimmed at its last compaction says so; a small one imports whole."""
    from omnigent.session_import import local as local_import
    from tests._helpers.claude_compaction import retained_compaction_transcript

    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / ".claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = retained_compaction_transcript(session_id=session_id)
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    if large:
        monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201, json={"session_id": "conv_cut", "status": "imported", "item_count": 4}
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert ("only its history from the last compaction onward" in result.output) is large
    posted = json.loads(route.calls.last.request.content)["items"]
    assert len(posted) == (4 if large else 5)


@respx.mock
def test_import_command_sends_force_override(tmp_path: Path) -> None:
    """The force flag asks the server to replace the previous source import."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345679"
    _write_claude_transcript(tmp_path, session_id, text="updated prompt")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_replaced", "status": "imported", "item_count": 1},
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id, "--force"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content)["force"] is True
    assert "conv_replaced" in result.output


@pytest.mark.parametrize("full_history", [False, True])
@respx.mock
def test_import_command_sends_compactions_only_with_full_history(
    tmp_path: Path, full_history: bool
) -> None:
    """``--full-history`` sends a compaction summary as a compaction item; off by default."""
    session_id = "a1b2c3d4-1234-5678-9abc-def01234567b"
    transcript = _write_claude_transcript(tmp_path, session_id, text="before compaction")
    with transcript.open("a", encoding="utf-8") as handle:
        for record in (
            {
                "type": "user",
                "uuid": "summary-1",
                "isCompactSummary": True,
                "message": {"role": "user", "content": "summary so far"},
            },
            {"type": "user", "uuid": "user-2", "message": {"role": "user", "content": "after"}},
        ):
            handle.write(json.dumps(record) + "\n")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201, json={"session_id": "conv_whole", "status": "imported", "item_count": 3}
        )
    )
    flag = ["--full-history"] if full_history else []

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id, *flag],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    posted = json.loads(route.calls.last.request.content)["items"]
    middle = "compaction" if full_history else "message"
    assert [item["type"] for item in posted] == ["message", middle, "message"]


@respx.mock
def test_import_command_names_and_files_the_imported_session(tmp_path: Path) -> None:
    """``--title`` replaces the harness title and ``--project`` files the import."""
    session_id = "a1b2c3d4-1234-5678-9abc-def01234567d"
    transcript = _write_claude_transcript(tmp_path, session_id, text="fix the login page")
    with transcript.open("a", encoding="utf-8") as handle:
        title_record = {"type": "custom-title", "customTitle": "Harness title"}
        handle.write(json.dumps(title_record) + "\n")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201, json={"session_id": "conv_filed", "status": "imported", "item_count": 1}
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            [
                "import",
                "--harness",
                "claude",
                "--session",
                session_id,
                "--title",
                "Fix login",
                "--project",
                "proj_1",
            ],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(route.calls.last.request.content)
    assert payload["title"] == "Fix login"
    assert payload["project_id"] == "proj_1"


def test_import_command_title_requires_a_single_session() -> None:
    """One title can't name every session of a batch."""
    result = CliRunner().invoke(
        cli, ["import", "--harness", "claude", "--last", "2", "--title", "Fix login"]
    )

    assert result.exit_code == 2
    assert "--title requires --session" in result.output


@respx.mock
def test_import_command_binds_local_host_when_configured(tmp_path: Path) -> None:
    """A machine that is itself a host binds the imported session to it."""
    from omnigent.host.identity import HostIdentity

    session_id = "a1b2c3d4-1234-5678-9abc-def01234567a"
    _write_claude_transcript(tmp_path, session_id, text="bind me")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_bound", "status": "imported", "item_count": 1},
        )
    )

    identity = HostIdentity(host_id="a1b2c3d4e5f67890abcdef1234567890", name="my-box")
    with (
        patch("omnigent.cli._resolve_attach_server", return_value=_BASE),
        # The autouse _no_ambient_host fixture stubs this to None; re-patch so
        # this machine looks like a configured host.
        patch(
            "omnigent.host.identity.load_host_identity_if_present",
            return_value=identity,
        ),
    ):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content)["host_id"] == (
        "a1b2c3d4e5f67890abcdef1234567890"
    )


@respx.mock
def test_import_command_keys_its_request_by_the_host_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With host routing on, the import routes by the host it binds, not another key.

    The default routing key reads the identity at its default path; the import's
    host comes from the effective config path, so only an explicit key matches it.
    """
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from omnigent.host.identity import HostIdentity

    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    session_id = "a1b2c3d4-1234-5678-9abc-def01234567d"
    _write_claude_transcript(tmp_path, session_id, text="route me")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_keyed", "status": "imported", "item_count": 1},
        )
    )
    identity = HostIdentity(host_id="a1b2c3d4e5f67890abcdef1234567890", name="my-box")

    def _identity_at(config_path: object = None) -> HostIdentity | None:
        return identity if config_path is not None else None

    with (
        patch("omnigent.cli._resolve_attach_server", return_value=_BASE),
        patch("omnigent.host.identity.load_host_identity_if_present", _identity_at),
    ):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    request = route.calls.last.request
    assert json.loads(request.content)["host_id"] == identity.host_id
    assert request.headers[OMNIGENT_SLICE_KEY_HEADER] == identity.host_id


@respx.mock
def test_import_command_no_host_skips_binding(tmp_path: Path) -> None:
    """``--no-host`` leaves the imported session unbound even on a registered host."""
    from omnigent.host.identity import HostIdentity

    session_id = "a1b2c3d4-1234-5678-9abc-def01234567c"
    _write_claude_transcript(tmp_path, session_id, text="stay unbound")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_unbound", "status": "imported", "item_count": 1},
        )
    )

    identity = HostIdentity(host_id="a1b2c3d4e5f67890abcdef1234567890", name="my-box")
    identity_read = MagicMock(return_value=identity)
    with (
        patch("omnigent.cli._resolve_attach_server", return_value=_BASE),
        patch("omnigent.host.identity.load_host_identity_if_present", identity_read),
    ):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id, "--no-host"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    identity_read.assert_not_called()
    assert "host_id" not in json.loads(route.calls.last.request.content)


@respx.mock
def test_import_command_omits_host_id_when_not_a_host(tmp_path: Path) -> None:
    """No host config means no host_id on the wire (unchanged behavior)."""
    session_id = "a1b2c3d4-1234-5678-9abc-def01234567b"
    _write_claude_transcript(tmp_path, session_id, text="no host")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_free", "status": "imported", "item_count": 1},
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    assert "host_id" not in json.loads(route.calls.last.request.content)


def test_import_command_rejects_cursor() -> None:
    """The import command rejects sources without a supported adapter."""
    result = CliRunner().invoke(
        cli,
        ["import", "--harness", "cursor", "--session", "cursor-session"],
    )

    assert result.exit_code == 2
    assert "Invalid value for '--harness'" in result.output


@respx.mock
def test_import_command_accepts_qwen_session(tmp_path: Path) -> None:
    """The public CLI accepts a newly supported JSONL harness."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / ".qwen" / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {
                "uuid": "user-1",
                "sessionId": session_id,
                "type": "user",
                "cwd": "/repo",
                "message": {"role": "user", "parts": [{"text": "hello"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_qwen", "status": "imported", "item_count": 1},
        )
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "qwen", "--session", session_id],
            env={"HOME": str(tmp_path), "QWEN_HOME": str(tmp_path / ".qwen")},
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(route.calls.last.request.content)
    assert payload["source"] == "qwen"
    assert payload["external_session_id"] == f"-repo:{session_id}"
    assert "conv_qwen" in result.output


@respx.mock
def test_import_command_accepts_opencode_session() -> None:
    """The CLI accepts OpenCode and uploads the session read from its v2 server."""
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201,
            json={"session_id": "conv_opencode", "status": "imported", "item_count": 1},
        )
    )
    session = OpenCodeSession(id="ses_cli", directory="/repo", raw={"id": "ses_cli"})
    messages: list[dict[str, Any]] = [
        {"id": "msg_user", "type": "user", "text": "hello", "time": {"created": 1}}
    ]

    class _Client:
        async def get_session(self, session_id: str) -> OpenCodeSession | None:
            return session if session_id == session.id else None

        async def list_messages(self, session_id: str) -> list[dict[str, Any]]:
            return messages

    @contextlib.asynccontextmanager
    async def _import_client() -> AsyncIterator[_Client]:
        yield _Client()

    with (
        patch("omnigent.cli._resolve_attach_server", return_value=_BASE),
        patch("omnigent.session_import.local._opencode_import_client", _import_client),
    ):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "opencode", "--session", "ses_cli"],
        )

    assert result.exit_code == 0, result.output
    payload = json.loads(route.calls.last.request.content)
    assert payload["source"] == "opencode"
    assert payload["external_session_id"] == "ses_cli"
    assert payload["workspace"] == "/repo"
    assert "conv_opencode" in result.output


def test_import_command_reports_opencode_discovery_failure() -> None:
    """Batch discovery surfaces a missing or broken OpenCode CLI cleanly."""
    with (
        patch("omnigent.session_import.local._opencode_user_store_exists", return_value=True),
        patch(
            "omnigent.session_import.local.find_opencode_cli",
            side_effect=OpenCodeCliNotFoundError("opencode CLI not found on PATH"),
        ),
    ):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "opencode", "--last", "1"],
        )

    assert result.exit_code == 1
    assert "opencode CLI not found on PATH" in result.output


@respx.mock
def test_import_command_imports_last_sessions_oldest_first_and_skips_duplicates(
    tmp_path: Path,
) -> None:
    """A batch preserves source recency, files each session, and treats duplicates as skips."""
    session_ids = (
        "a1b2c3d4-1234-5678-9abc-def012345671",
        "a1b2c3d4-1234-5678-9abc-def012345672",
        "a1b2c3d4-1234-5678-9abc-def012345673",
    )
    for modified_at, session_id in enumerate(session_ids, start=1):
        _write_claude_transcript(
            tmp_path,
            session_id,
            text=f"prompt {modified_at}",
            modified_at=modified_at,
        )

    # Batch sessions import concurrently, so the response can't be keyed to POST
    # arrival order: key it to the session so the assertions stay deterministic.
    def _respond(request: httpx.Request) -> httpx.Response:
        ext = json.loads(request.content)["external_session_id"]
        if ext == session_ids[2]:
            return httpx.Response(409, json={"error": {"message": "already imported"}})
        return httpx.Response(
            201, json={"session_id": "imported-middle", "status": "imported", "item_count": 1}
        )

    route = respx.post(f"{_BASE}/v1/imports").mock(side_effect=_respond)

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "2", "--project", "proj_1"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    payloads = [json.loads(call.request.content) for call in route.calls]
    # Both most-recent sessions were posted (order-independent under concurrency).
    assert {payload["external_session_id"] for payload in payloads} == set(session_ids[1:])
    assert [payload["project_id"] for payload in payloads] == ["proj_1", "proj_1"]
    assert [payload["title"] for payload in payloads] == [None, None]
    # Reported oldest-first regardless of which worker finished first.
    assert result.output.index(session_ids[1]) < result.output.index(session_ids[2])
    assert "Imported: 1" in result.output
    assert "Already imported: 1" in result.output
    assert "Failed: 0" in result.output


@respx.mock
def test_import_command_batch_reports_oldest_first_despite_completion_order(
    tmp_path: Path,
) -> None:
    """Batch output follows the requested oldest-first order even when the
    slowest session's worker completes last."""
    import time

    session_ids = (
        "a1b2c3d4-1234-5678-9abc-def0123456a1",
        "a1b2c3d4-1234-5678-9abc-def0123456a2",
        "a1b2c3d4-1234-5678-9abc-def0123456a3",
    )
    for modified_at, session_id in enumerate(session_ids, start=1):
        _write_claude_transcript(
            tmp_path, session_id, text=f"p{modified_at}", modified_at=modified_at
        )

    # --last 3 imports oldest-first (ascending modified order). Delay the oldest
    # the most so it finishes last; a completion-ordered report would misorder.
    delays = {session_ids[0]: 0.15, session_ids[1]: 0.05, session_ids[2]: 0.0}

    def _respond(request: httpx.Request) -> httpx.Response:
        ext = json.loads(request.content)["external_session_id"]
        time.sleep(delays[ext])
        return httpx.Response(
            201, json={"session_id": f"c-{ext[-2:]}", "status": "imported", "item_count": 1}
        )

    respx.post(f"{_BASE}/v1/imports").mock(side_effect=_respond)

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "3"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 0, result.output
    positions = [result.output.index(sid) for sid in session_ids]
    assert positions == sorted(positions), result.output
    assert "Imported: 3" in result.output


@respx.mock
def test_import_command_continues_batch_after_session_failure(tmp_path: Path) -> None:
    """One invalid server response does not prevent later sessions importing."""
    session_ids = (
        "a1b2c3d4-1234-5678-9abc-def012345674",
        "a1b2c3d4-1234-5678-9abc-def012345675",
    )
    for modified_at, session_id in enumerate(session_ids, start=1):
        _write_claude_transcript(
            tmp_path,
            session_id,
            text=f"prompt {modified_at}",
            modified_at=modified_at,
        )
    route = respx.post(f"{_BASE}/v1/imports").mock(
        side_effect=[
            httpx.Response(422, json={"error": {"message": "invalid transcript"}}),
            httpx.Response(
                201,
                json={"session_id": "imported-new", "status": "imported", "item_count": 1},
            ),
        ]
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "2"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 1
    assert len(route.calls) == 2
    assert "Imported: 1" in result.output
    assert "Failed: 1" in result.output


@respx.mock
def test_import_command_continues_batch_after_network_failure(tmp_path: Path) -> None:
    """A per-session network failure (e.g. a read timeout on a large session)
    is counted as a failure without aborting the rest of the batch."""
    session_ids = (
        "a1b2c3d4-1234-5678-9abc-def012345676",
        "a1b2c3d4-1234-5678-9abc-def012345677",
    )
    for modified_at, session_id in enumerate(session_ids, start=1):
        _write_claude_transcript(
            tmp_path,
            session_id,
            text=f"prompt {modified_at}",
            modified_at=modified_at,
        )

    # Concurrency makes POST arrival order nondeterministic, so key the outcome
    # to the session: the oldest times out, the newest imports.
    def _respond(request: httpx.Request) -> httpx.Response:
        ext = json.loads(request.content)["external_session_id"]
        if ext == session_ids[0]:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(
            201, json={"session_id": "imported-new", "status": "imported", "item_count": 1}
        )

    respx.post(f"{_BASE}/v1/imports").mock(side_effect=_respond)

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "2"],
            env={"HOME": str(tmp_path)},
        )

    assert result.exit_code == 1, result.output
    assert "Imported: 1" in result.output
    assert "Failed: 1" in result.output
    assert "Could not reach the Omnigent server" in result.output


@respx.mock
def test_import_command_reports_a_ban_as_the_servers_rejection(tmp_path: Path) -> None:
    """The administrator ban ends a single import after one send, as the ban itself."""
    from omnigent.server_rejection import BAN_DETAIL, ServerRejectionError

    session_id = "a1b2c3d4-1234-5678-9abc-def0123456b0"
    _write_claude_transcript(tmp_path, session_id, text="prompt")
    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(403, json={"detail": BAN_DETAIL})
    )

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", session_id],
            env={"HOME": str(tmp_path)},
            standalone_mode=False,
        )

    assert isinstance(result.exception, ServerRejectionError), result.output
    assert result.exception.rejection.banned
    assert len(route.calls) == 1


@respx.mock
@pytest.mark.parametrize("other_failure", [False, True], ids=["only-rate-limited", "mixed"])
def test_import_command_batch_reports_the_rate_limit_only_if_every_failure_was_one(
    tmp_path: Path, other_failure: bool
) -> None:
    """A batch ends with the rate limit only when each chat that failed was rate limited.

    One chat's 429 is past the retry budget, so it's reported without a wait. Another
    chat's ordinary failure keeps the plain error, so a script can tell the two apart.
    """
    from omnigent.server_rejection import RATE_LIMITED_EXIT_CODE, ServerRejectionError

    session_ids = [f"a1b2c3d4-1234-5678-9abc-def0123456b{index}" for index in (1, 2, 3)]
    for modified_at, session_id in enumerate(session_ids, start=1):
        _write_claude_transcript(
            tmp_path, session_id, text=f"prompt {modified_at}", modified_at=modified_at
        )
    limited, plain = session_ids[0], session_ids[1]

    def _respond(request: httpx.Request) -> httpx.Response:
        ext = json.loads(request.content)["external_session_id"]
        if ext == limited:
            return httpx.Response(429, headers={"retry-after": "120"}, json={"detail": "slow"})
        if ext == plain and other_failure:
            return httpx.Response(422, json={"error": {"message": "invalid transcript"}})
        return httpx.Response(
            201, json={"session_id": f"imported-{ext[-2:]}", "status": "imported", "item_count": 1}
        )

    route = respx.post(f"{_BASE}/v1/imports").mock(side_effect=_respond)

    with patch("omnigent.cli._resolve_attach_server", return_value=_BASE):
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "3"],
            env={"HOME": str(tmp_path)},
            standalone_mode=False,
        )

    assert len(route.calls) == 3
    assert f"Failed: {2 if other_failure else 1}" in result.output
    if other_failure:
        assert isinstance(result.exception, click.ClickException)
        assert not isinstance(result.exception, ServerRejectionError)
    else:
        assert isinstance(result.exception, ServerRejectionError), result.output
        assert result.exception.rejection.exit_code == RATE_LIMITED_EXIT_CODE
        assert str(result.exception) == (
            "1 session(s) failed to import: Rate limited by the server; retry in 120 s."
        )


def test_import_command_requires_exactly_one_session_selector() -> None:
    """Single and batch selectors cannot be omitted or combined."""
    runner = CliRunner()

    missing = runner.invoke(cli, ["import", "--harness", "claude"])
    combined = runner.invoke(
        cli,
        ["import", "--harness", "claude", "--session", "session-id", "--last", "2"],
    )

    assert missing.exit_code == 2
    assert combined.exit_code == 2
    assert "Provide exactly one of --session or --last" in missing.output
    assert "Provide exactly one of --session or --last" in combined.output


def test_import_command_limits_batch_size() -> None:
    """The CLI rejects batch sizes above the safety cap."""
    result = CliRunner().invoke(
        cli,
        ["import", "--harness", "codex", "--last", "1001"],
    )

    assert result.exit_code == 2
    assert "1001 is not in the range 1<=x<=1000" in result.output


def test_import_command_all_harnesses_requires_last() -> None:
    """``--harness all`` with a single --session is a usage error."""
    result = CliRunner().invoke(
        cli,
        ["import", "--harness", "all", "--session", "some-id"],
    )

    assert result.exit_code == 2
    assert "--harness all requires --last" in result.output


@respx.mock
def test_import_command_all_harnesses_spans_sources() -> None:
    """``--harness all --last`` imports the globally-recent targets across harnesses."""
    from omnigent.entities import NewConversationItem, parse_item_data
    from omnigent.session_import.models import LocalSessionImport

    # The cross-harness selector already merged/ranked; the CLI just loads these.
    def fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("codex", "x1"), ("claude", "c1")]

    def fake_load(source: str, session_id: str, *, full_history: bool) -> LocalSessionImport:
        item = NewConversationItem(
            type="message",
            response_id="r1",
            data=parse_item_data(
                "message",
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            ),
        )
        return LocalSessionImport(
            source=source,  # type: ignore[arg-type]
            external_session_id=session_id,
            workspace=None,
            items=(item,),
        )

    route = respx.post(f"{_BASE}/v1/imports").mock(
        return_value=httpx.Response(
            201, json={"session_id": "x", "status": "imported", "item_count": 1}
        )
    )

    with (
        patch("omnigent.cli._resolve_attach_server", return_value=_BASE),
        patch("omnigent.session_import.local.list_recent_sessions_across_harnesses", fake_across),
        patch("omnigent.session_import.local.load_local_session", fake_load),
    ):
        result = CliRunner().invoke(cli, ["import", "--harness", "all", "--last", "5"])

    assert result.exit_code == 0, result.output
    # One POST per returned target, each tagged with its own source.
    posted_sources = {json.loads(call.request.content)["source"] for call in route.calls}
    assert posted_sources == {"claude", "codex"}
    assert "Imported: 2" in result.output
