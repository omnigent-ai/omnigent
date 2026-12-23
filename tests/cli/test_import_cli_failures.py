"""``omnigent import`` reports each failed session with its reason, fix commands,
retry hint and exit code.

The command runs against canned ``/v1/imports`` replies in both the current and the
older server body shapes."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
from click.testing import CliRunner, Result

from omnigent.cli import cli
from omnigent.cli_diagnostics import suppresses_recovery_hint
from omnigent.session_import.errors import ImportErrorCode

_BASE = "http://localhost:6767"
# Harness home overrides that would point discovery away from the throwaway HOME.
_HARNESS_HOME_VARS = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "QWEN_HOME", "PI_CODING_AGENT_DIR")


_IDS = (
    "a1b2c3d4-1234-5678-9abc-def012345671",
    "a1b2c3d4-1234-5678-9abc-def012345672",
    "a1b2c3d4-1234-5678-9abc-def012345673",
)


def _write_claude_transcript(home: Path, session_id: str, *, modified_at: int) -> None:
    transcript = home / ".claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "type": "user",
        "uuid": "u1",
        "cwd": "/repo",
        "message": {"role": "user", "content": "hi"},
    }
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")
    os.utime(transcript, (modified_at, modified_at))


def _response(status: int, body: Any) -> httpx.Response:
    request = httpx.Request("POST", f"{_BASE}/v1/imports")
    if isinstance(body, str):
        return httpx.Response(status, text=body, request=request)
    return httpx.Response(status, json=body, request=request)


def _imported(session_id: str = "conv_new") -> httpx.Response:
    return _response(201, {"session_id": session_id, "status": "imported", "item_count": 1})


class ImportCliTestCase(unittest.TestCase):
    """Runs ``omnigent import`` in a throwaway HOME with canned server replies."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for modified_at, session_id in enumerate(_IDS, start=1):
            _write_claude_transcript(self.home, session_id, modified_at=modified_at)
        self.enterContext(mock.patch("omnigent.cli._resolve_attach_server", return_value=_BASE))
        self.replies: dict[str, httpx.Response] = {}
        self.posts: list[dict[str, Any]] = []

        def _post(url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            assert url == f"{_BASE}/v1/imports"
            self.posts.append(json)
            return self.replies.get(json["external_session_id"], _imported())

        self.enterContext(mock.patch("httpx.post", side_effect=_post))

    def env(self) -> dict[str, str | None]:
        """A throwaway HOME, with the harness home and server-token overrides an ambient
        shell may set unset."""
        return {
            "HOME": str(self.home),
            "OMNIGENT_CONFIG_HOME": str(self.home / ".omnigent"),
            "OMNIGENT_REMOTE_AUTH_TOKEN": None,
            **dict.fromkeys(_HARNESS_HOME_VARS),
        }

    def run_cli(self, *args: str) -> Result:
        return CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", *args],
            env=self.env(),
        )


class ImportCliFailureReportingTest(ImportCliTestCase):
    def test_batch_lists_each_reason_and_offers_a_retry(self) -> None:
        self.replies[_IDS[1]] = _response(
            413,
            {
                "error": {
                    "code": "invalid_input",
                    "message": "This session is too large to import: one message is 5 MB "
                    "after compression (limit 4 MB).",
                    "import_code": ImportErrorCode.SESSION_TOO_LARGE,
                    "retryable": False,
                }
            },
        )
        self.replies[_IDS[2]] = _response(
            503,
            {
                "error": {
                    "code": "internal_error",
                    "message": "This workspace's encryption key couldn't be used "
                    "to save the session.",
                    "import_code": ImportErrorCode.ENCRYPTION_UNAVAILABLE,
                    "retryable": True,
                }
            },
        )
        result = self.run_cli("--last", "3")
        assert result.exit_code == 1, result.output
        assert (
            f"Failed {_IDS[1]}: Import failed (413): This session is too large to import"
            in result.output
        )
        assert (
            f"Failed {_IDS[2]}: Import failed (503): This workspace's encryption key"
            in result.output
        )
        assert "Imported: 1" in result.output and "Failed: 2" in result.output
        assert "Run the same command again to retry" in result.output

    def test_half_written_import_is_a_failure_that_names_the_force_command(self) -> None:
        # A row a crashed import left has no external id, so it is neither imported nor
        # already imported; the server's message names the command that replaces it.
        command = f"omnigent import --harness claude --session {_IDS[1]} --force"
        self.replies[_IDS[1]] = _response(
            409,
            {
                "error": {
                    "code": "conflict",
                    "message": "This claude session's earlier import did not finish. "
                    f"Run `{command}` to replace it.",
                    "import_code": ImportErrorCode.IMPORT_INCOMPLETE,
                    "retryable": False,
                }
            },
        )
        result = self.run_cli("--last", "3")
        assert result.exit_code == 1, result.output
        assert (
            f"Failed {_IDS[1]}: Import failed (409): This claude session's earlier import "
            "did not finish" in result.output
        )
        assert f"`{command}`" in result.output
        assert "Already imported: 0" in result.output and "Failed: 1" in result.output

    def test_an_older_servers_half_written_conflict_is_not_already_imported(self) -> None:
        # A server from before import codes answers a half-written import with a bare 409;
        # only its duplicate wording means already imported.
        command = f"omnigent import --harness claude --session {_IDS[0]} --force"
        self.replies[_IDS[0]] = _response(
            409,
            {
                "error": {
                    "code": "conflict",
                    "message": "This claude session's earlier import did not finish. "
                    f"Run `{command}` to replace it.",
                }
            },
        )
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code != 0, result.output
        assert f"`{command}`" in result.output
        assert "Already imported" not in result.output

    def test_no_retry_hint_when_nothing_can_succeed_on_retry(self) -> None:
        self.replies[_IDS[2]] = _response(
            413,
            {
                "error": {
                    "message": "too large",
                    "import_code": ImportErrorCode.SESSION_TOO_LARGE,
                    "retryable": False,
                }
            },
        )
        result = self.run_cli("--last", "1")
        assert result.exit_code == 1, result.output
        assert "Run the same command again" not in result.output

    def test_fix_commands_are_printed_indented(self) -> None:
        self.replies[_IDS[0]] = _response(
            409,
            {
                "error": {
                    "code": "conflict",
                    "message": "Your machine's Python was built without SQLite.",
                    "import_code": "host_python_missing_sqlite",
                    "retryable": False,
                    "fix_commands": [
                        {"label": "macOS", "command": "brew install sqlite"},
                        {"label": "Linux", "command": "sudo apt-get install libsqlite3-dev"},
                        {"label": "no command"},
                    ],
                }
            },
        )
        # A non-duplicate 409 from a newer server is a failure, not a skip.
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code == 1, result.output
        assert "Python was built without SQLite" in result.output
        assert "\n    macOS: brew install sqlite\n" in result.output
        assert "\n    Linux: sudo apt-get install libsqlite3-dev\n" in result.output
        assert "no command" not in result.output

    def test_plain_string_fix_commands_from_older_servers_still_print(self) -> None:
        self.replies[_IDS[0]] = _response(
            409,
            {
                "error": {
                    "message": "No SQLite.",
                    "import_code": "host_python_missing_sqlite",
                    "fix_commands": ["macOS: brew install sqlite"],
                }
            },
        )
        result = self.run_cli("--session", _IDS[0])
        assert "\n    macOS: brew install sqlite\n" in result.output

    def test_internal_failure_shows_its_error_id(self) -> None:
        self.replies[_IDS[0]] = _response(
            500,
            {
                "error": {
                    "code": "internal_error",
                    "message": "Import stopped because of an internal error. Try again.",
                    "import_code": ImportErrorCode.INTERNAL,
                    "retryable": True,
                    "error_id": "err_0123",
                }
            },
        )
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code == 1, result.output
        assert (
            "Import stopped because of an internal error. Try again. (error ID: err_0123)"
            in result.output
        )

    def test_older_server_bodies_still_read(self) -> None:
        self.replies[_IDS[1]] = _response(
            500, {"error": {"code": "internal_error", "message": "An internal error occurred."}}
        )
        self.replies[_IDS[2]] = _response(502, "<html>bad gateway</html>")
        result = self.run_cli("--last", "3")
        assert result.exit_code == 1, result.output
        assert "Import failed (500): An internal error occurred." in result.output
        assert "Import failed (502): <html>bad gateway</html>" in result.output
        # Unknown failures count as retryable.
        assert "Run the same command again to retry" in result.output

    def test_rejected_requests_get_no_retry_hint(self) -> None:
        # A request the server rejects as sent gets a 4xx with no import code, which
        # fails the same way re-sent.
        cases: list[tuple[str, int, Any]] = [
            (
                "invalid_input",
                400,
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "Invalid imported 'no_such_item_type' item: unknown type",
                    }
                },
            ),
            ("forbidden", 403, {"error": {"code": "forbidden", "message": "Forbidden."}}),
            ("not found", 404, {"detail": "project not found"}),
        ]
        for name, status, body in cases:
            with self.subTest(name):
                self.replies[_IDS[2]] = _response(status, body)
                result = self.run_cli("--last", "1")
                assert result.exit_code == 1, result.output
                assert f"Import failed ({status})" in result.output
                assert "Run the same command again" not in result.output

    def test_clean_batch_exits_zero(self) -> None:
        result = self.run_cli("--last", "3")
        assert result.exit_code == 0, result.output
        assert "Imported: 3" in result.output and "Failed: 0" in result.output
        assert len(self.posts) == 3


class ImportCliStaleHostHintTest(ImportCliTestCase):
    """The top-level ``omnigent stop`` hint is only for host-tunnel failures."""

    def _raised(self, *args: str) -> BaseException:
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", *args],
            env=self.env(),
            standalone_mode=False,
        )
        assert result.exception is not None, result.output
        return result.exception

    def test_storage_and_validation_failures_get_no_hint(self) -> None:
        for status, code in [
            (413, ImportErrorCode.SESSION_TOO_LARGE),
            (503, ImportErrorCode.ENCRYPTION_UNAVAILABLE),
            (500, ImportErrorCode.INTERNAL),
            (422, None),
        ]:
            with self.subTest(status=status):
                body: dict[str, Any] = {"error": {"message": "no", "import_code": code}}
                if code is None:
                    body = {"detail": [{"loc": ["body", "items"], "msg": "too many"}]}
                self.replies[_IDS[0]] = _response(status, body)
                assert suppresses_recovery_hint(self._raised("--session", _IDS[0]))
                self.replies[_IDS[2]] = _response(status, body)
                assert suppresses_recovery_hint(self._raised("--last", "1"))

    def test_missing_local_session_gets_no_hint(self) -> None:
        assert suppresses_recovery_hint(self._raised("--session", "no-such-session"))

    def test_host_tunnel_failures_keep_the_hint(self) -> None:
        self.replies[_IDS[0]] = _response(
            409, {"error": {"message": "no", "import_code": ImportErrorCode.HOST_OFFLINE}}
        )
        assert not suppresses_recovery_hint(self._raised("--session", _IDS[0]))

    def test_rejected_credential_names_its_checks_instead_of_the_hint(self) -> None:
        for args in (("--session", _IDS[0]), ("--last", "1")):
            with self.subTest(args=args):
                self.replies[_IDS[0]] = _response(401, {"detail": "Authentication required"})
                self.replies[_IDS[2]] = _response(401, {"detail": "Authentication required"})
                raised = self._raised(*args)
                assert suppresses_recovery_hint(raised)
                message = str(raised)
                assert "DATABRICKS_CONFIG_PROFILE" in message, message
                assert f"login {_BASE}`" in message, message
                assert "OMNIGENT_REMOTE_AUTH_TOKEN" not in message, message

    def test_rejected_credential_hint_omits_url_userinfo(self) -> None:
        from omnigent.cli import _rejected_import_credential_hint

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            os.environ.pop("OMNIGENT_REMOTE_AUTH_TOKEN", None)
            os.environ["OMNIGENT_CONFIG_HOME"] = str(self.home / ".omnigent")
            hint = _rejected_import_credential_hint("http://alice:s3cr%40t@127.0.0.1:6767")
        assert "s3cr" not in hint and "alice" not in hint, hint
        assert "login http://127.0.0.1:6767`" in hint, hint


class ImportCliAlreadyImportedTest(ImportCliTestCase):
    def test_single_session_duplicate_exits_zero_with_its_link(self) -> None:
        bodies = {
            "current server": {
                "error": {
                    "code": "conflict",
                    "message": "This claude session already exists as conv_old",
                    "import_code": ImportErrorCode.ALREADY_IMPORTED,
                    "retryable": False,
                    "session_id": "conv_old",
                }
            },
            "older server": {
                "error": {
                    "code": "conflict",
                    "message": "This claude session already exists as conv_old",
                }
            },
        }
        for label, body in bodies.items():
            with self.subTest(server=label):
                self.replies[_IDS[0]] = _response(409, body)
                result = self.run_cli("--session", _IDS[0])
                assert result.exit_code == 0, result.output
                assert (
                    f"Already imported as {_BASE}/c/conv_old (use --force to replace)"
                    in result.output
                )

    def test_duplicate_without_an_id_still_exits_zero(self) -> None:
        self.replies[_IDS[0]] = _response(409, {"error": {"message": "already imported"}})
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code == 0, result.output
        assert "Already imported (use --force to replace)" in result.output

    def test_batch_names_where_each_duplicate_lives(self) -> None:
        self.replies[_IDS[2]] = _response(
            409,
            {
                "error": {
                    "message": "dup",
                    "import_code": ImportErrorCode.ALREADY_IMPORTED,
                    "session_id": "conv_dup",
                }
            },
        )
        result = self.run_cli("--last", "2")
        assert result.exit_code == 0, result.output
        assert f"Already imported {_IDS[2]} as {_BASE}/c/conv_dup; skipped." in result.output
        assert "Already imported: 1" in result.output


class ImportCliValidationErrorTest(ImportCliTestCase):
    def test_422_shows_the_first_readable_message(self) -> None:
        detail = [
            {
                "type": "missing",
                "loc": ["body", "items", 0, "response_id"],
                "msg": "Field required",
            },
            {"type": "string_too_long", "loc": ["body", "title"], "msg": "too long"},
        ]
        self.replies[_IDS[0]] = _response(422, {"detail": detail})
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code == 1, result.output
        assert "Import failed (422): items.0.response_id: Field required" in result.output
        assert "string_too_long" not in result.output and "'loc'" not in result.output

    def test_value_error_prefix_and_long_paths_are_trimmed(self) -> None:
        detail = [
            {
                "loc": ["body", "external_session_id"],
                "msg": "Value error, external_session_id must not be blank",
            },
        ]
        self.replies[_IDS[0]] = _response(422, {"detail": detail})
        result = self.run_cli("--session", _IDS[0])
        assert (
            "Import failed (422): external_session_id: external_session_id must not be blank"
            in result.output
        )
        long_loc = ["body", "items", 12345, "data", "content", 0, "source", "media_type_extra"]
        self.replies[_IDS[0]] = _response(
            422, {"detail": [{"loc": long_loc, "msg": "Input should be a string"}]}
        )
        result = self.run_cli("--session", _IDS[0])
        assert "Import failed (422): Input should be a string" in result.output

    def test_validation_failures_are_not_retryable(self) -> None:
        self.replies[_IDS[2]] = _response(
            422,
            {
                "detail": [
                    {"loc": ["body", "items"], "msg": "List should have at most 100000 items"}
                ]
            },
        )
        result = self.run_cli("--last", "1")
        assert "items: List should have at most 100000 items" in result.output
        assert "Run the same command again" not in result.output

    def test_unreadable_detail_falls_back_to_the_body(self) -> None:
        self.replies[_IDS[0]] = _response(422, {"detail": [{"loc": ["body"]}]})
        result = self.run_cli("--session", _IDS[0])
        assert result.exit_code == 1
        assert "Import failed (422): " in result.output


if __name__ == "__main__":
    unittest.main()
