"""``omnigent session delete`` against a mocked ``/v1/sessions``."""

from __future__ import annotations

import time

import click
import httpx
import pytest
from click.testing import CliRunner

from omnigent import cli as cli_mod

_DAY = 86400


def _row(session_id: str, status: str, idle_days: float, title: str = "") -> dict[str, object]:
    now = int(time.time())
    return {
        "id": session_id,
        "status": status,
        "created_at": now - int(idle_days * _DAY) - 60,
        "updated_at": now - int(idle_days * _DAY),
        "title": title,
    }


class _FakeServer:
    """In-memory ``GET /v1/sessions`` and ``DELETE /v1/sessions/{id}``."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.pages = [
            {
                "data": [
                    _row("conv_old_failed", "failed", 10, "Nightly sync"),
                    _row("conv_new_failed", "failed", 1, "Nightly sync"),
                ],
                "has_more": True,
                "last_id": "conv_new_failed",
            },
            {
                "data": [
                    _row("conv_old_idle", "idle", 10, "Review"),
                    _row("conv_old_running", "running", 10, "Long job"),
                ],
                "has_more": False,
                "last_id": "conv_old_running",
            },
        ]
        self.delete_status: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.method == "DELETE":
            session_id = request.url.path.rsplit("/", 1)[-1]
            status = self.delete_status.get(session_id, 200)
            if status == 200:
                return httpx.Response(200, json={"id": session_id, "deleted": True})
            return httpx.Response(status, json={"error": {"message": f"refused {session_id}"}})
        assert request.url.params.get("visibility") == "mine"
        page = 1 if request.url.params.get("after") == "conv_new_failed" else 0
        return httpx.Response(200, json=self.pages[page])

    def deleted(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[-1] for r in self.seen if r.method == "DELETE"]

    def list_params(self) -> list[httpx.QueryParams]:
        return [r.url.params for r in self.seen if r.method == "GET"]


@pytest.fixture()
def server(monkeypatch: pytest.MonkeyPatch) -> _FakeServer:
    """Route the CLI's real API client to :class:`_FakeServer`."""
    from omnigent.server_rejection import RateLimitRetryingClient
    from omnigent.util.server_url import ServerUrl

    fake = _FakeServer()
    monkeypatch.setattr(
        cli_mod, "_resolve_attach_server_url", lambda server, configured: ServerUrl("http://t")
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **kwargs: {})
    monkeypatch.setattr(
        "omnigent.server_rejection.RateLimitRetryingClient",
        lambda **kwargs: RateLimitRetryingClient(
            transport=httpx.MockTransport(fake), base_url=kwargs["base_url"]
        ),
    )
    return fake


def _invoke(*args: str, stdin: str | None = None) -> click.testing.Result:
    return CliRunner().invoke(cli_mod.cli, ["session", "delete", *args], input=stdin)


def test_ids_delete_exactly_those_sessions_without_listing(server: _FakeServer) -> None:
    result = _invoke("conv_a", "conv_b")
    assert result.exit_code == 0, result.output
    assert server.deleted() == ["conv_a", "conv_b"]
    assert server.list_params() == []
    assert "Deleted 2, skipped 0, failed 0." in result.output


def test_filters_page_through_every_session_and_match_status_and_age(server: _FakeServer) -> None:
    result = _invoke("--status", "failed", "--older-than", "7d", "--yes")
    assert result.exit_code == 0, result.output
    assert server.deleted() == ["conv_old_failed"]
    assert len(server.list_params()) == 2


def test_server_side_filters_are_forwarded(server: _FakeServer) -> None:
    result = _invoke("--project", "", "--title", "sync", "--include-archived", "--dry-run")
    assert result.exit_code == 0, result.output
    params = server.list_params()[0]
    assert params["project"] == ""
    assert params["search_query"] == "sync"
    assert params["search_scope"] == "title"
    assert params["include_archived"] == "true"
    assert params["kind"] == "default"


def test_running_sessions_are_left_alone_unless_named(server: _FakeServer) -> None:
    broad = _invoke("--older-than", "7d", "--yes")
    assert broad.exit_code == 0, broad.output
    assert server.deleted() == ["conv_old_failed", "conv_old_idle"]

    named = _invoke("--status", "running", "--yes")
    assert named.exit_code == 0, named.output
    assert server.deleted()[-1:] == ["conv_old_running"]


def test_dry_run_lists_matches_and_deletes_nothing(server: _FakeServer) -> None:
    result = _invoke("--status", "failed", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "2 session(s) match:" in result.output
    assert "conv_old_failed" in result.output and "conv_new_failed" in result.output
    assert server.deleted() == []


def test_declining_the_prompt_deletes_nothing(server: _FakeServer) -> None:
    declined = _invoke("--status", "failed", stdin="n\n")
    assert declined.exit_code != 0
    assert "Delete these 2 session(s)?" in declined.output
    assert server.deleted() == []

    accepted = _invoke("--status", "failed", stdin="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert server.deleted() == ["conv_old_failed", "conv_new_failed"]


def test_a_missing_session_is_skipped_and_a_refused_one_fails(server: _FakeServer) -> None:
    server.delete_status = {"conv_gone": 404, "conv_shared": 403}
    result = _invoke("conv_gone", "conv_shared", "conv_ok")
    assert result.exit_code != 0
    assert server.deleted() == ["conv_gone", "conv_shared", "conv_ok"]
    assert "Skipped conv_gone: not found" in result.output
    assert "Failed conv_shared: refused conv_shared" in result.output
    assert "Deleted 1, skipped 1, failed 1." in result.output


def test_delete_branch_is_sent_to_the_server(server: _FakeServer) -> None:
    result = _invoke("conv_a", "--delete-branch")
    assert result.exit_code == 0, result.output
    delete = next(r for r in server.seen if r.method == "DELETE")
    assert delete.url.params["delete_branch"] == "true"


def test_no_match_says_so(server: _FakeServer) -> None:
    result = _invoke("--status", "waiting", "--yes")
    assert result.exit_code == 0, result.output
    assert "No sessions match." in result.output
    assert server.deleted() == []


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("conv_a", "--status", "failed"),
    ],
)
def test_ids_and_filters_are_exclusive_and_one_is_required(
    server: _FakeServer, args: tuple[str, ...]
) -> None:
    result = _invoke(*args)
    assert result.exit_code == 2
    assert server.seen == []


@pytest.mark.parametrize("value", ["7", "d", "0d", "-1d", "7y", "1.5h"])
def test_an_unknown_age_is_rejected(server: _FakeServer, value: str) -> None:
    result = _invoke("--older-than", value)
    assert result.exit_code == 2
    assert "is not an age like" in result.output
    assert server.seen == []


@pytest.mark.parametrize(
    ("value", "seconds"), [("30m", 1800), ("12h", 43200), ("7d", 604800), ("2W", 1209600)]
)
def test_parse_age(value: str, seconds: int) -> None:
    assert cli_mod._parse_age(value) == seconds


def _keys_to_picker(keys: str) -> list[str] | None:
    """Run the real checkbox list on the sample rows, typing ``keys``."""
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    rows = [_row("conv_a", "failed", 3, "First"), _row("conv_b", "idle", 1, "Second")]
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(keys)
        return cli_mod._pick_sessions_to_delete(rows, time.time())


def test_the_picker_returns_the_ticked_sessions() -> None:
    # Tick the second row, then Tab to Delete and press Enter.
    assert _keys_to_picker("\x1b[B \t\r") == ["conv_b"]


def test_the_picker_returns_none_on_cancel() -> None:
    # Tick a row, then Tab twice to Cancel.
    assert _keys_to_picker(" \t\t\r") is None


def test_the_picker_returns_no_sessions_when_nothing_is_ticked() -> None:
    # Tab straight to Delete and press Enter without ticking a row.
    assert _keys_to_picker("\t\r") == []


class _Picker:
    """Stands in for the checkbox list: records the rows offered, returns ``ticked``."""

    def __init__(self) -> None:
        self.offered: list[list[str]] = []
        self.ticked: list[str] | None = ["conv_old_idle"]

    def __call__(self, rows: list[dict[str, object]], now: float) -> list[str] | None:
        self.offered.append([str(row["id"]) for row in rows])
        return self.ticked


@pytest.fixture()
def picker(monkeypatch: pytest.MonkeyPatch) -> _Picker:
    """Pretend to run in a terminal, and replace the checkbox list."""
    fake = _Picker()
    monkeypatch.setattr(cli_mod, "_can_show_picker", lambda: True)
    monkeypatch.setattr(cli_mod, "_pick_sessions_to_delete", fake)
    return fake


def test_pick_deletes_only_the_ticked_sessions(server: _FakeServer, picker: _Picker) -> None:
    result = _invoke("--pick")
    assert result.exit_code == 0, result.output
    assert picker.offered[0] == ["conv_old_failed", "conv_new_failed", "conv_old_idle"]
    assert server.deleted() == ["conv_old_idle"]


def test_pick_applies_filters_before_offering_rows(server: _FakeServer, picker: _Picker) -> None:
    picker.ticked = ["conv_new_failed"]
    result = _invoke("--pick", "--status", "failed", "--dry-run")
    assert result.exit_code == 0, result.output
    assert picker.offered[0] == ["conv_old_failed", "conv_new_failed"]
    assert "Would delete conv_new_failed" in result.output
    assert "conv_old_failed" not in result.output
    assert server.deleted() == []


@pytest.mark.parametrize("ticked", [None, []], ids=["cancel", "delete-with-nothing-ticked"])
def test_cancelling_the_picker_deletes_nothing(
    server: _FakeServer, picker: _Picker, ticked: list[str] | None
) -> None:
    picker.ticked = ticked
    result = _invoke("--pick")
    assert result.exit_code == 0, result.output
    assert "Nothing deleted." in result.output
    assert server.deleted() == []


@pytest.mark.parametrize("args", [("--pick", "conv_a"), ("--pick", "--yes")])
def test_pick_refuses_ids_and_yes(
    server: _FakeServer, picker: _Picker, args: tuple[str, ...]
) -> None:
    result = _invoke(*args)
    assert result.exit_code == 2
    assert server.seen == []


def test_pick_needs_a_terminal(server: _FakeServer) -> None:
    result = _invoke("--pick")
    assert result.exit_code == 2
    assert "--pick needs an interactive terminal." in result.output
    assert server.seen == []
