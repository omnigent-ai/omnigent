"""Tests for ``omnigent session send``: steer a running session from the shell."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import httpx
import pytest
import respx
from click.testing import CliRunner

from omnigent.cli import cli

_BASE = "http://localhost:6767"
_SESSION = "conv_worker"


def _headers(server_url: str | None = None, *, host_id: str | None, **_: object) -> dict[str, str]:
    return {"X-Routed-Host": host_id or ""}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[respx.MockRouter]:
    monkeypatch.setenv("OMNIGENT_SERVER", _BASE)
    monkeypatch.setattr("omnigent.cli._load_effective_config", dict)
    monkeypatch.setattr("omnigent.chat._remote_headers", _headers)
    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        lambda: SimpleNamespace(host_id="host_local"),
    )
    with respx.mock(assert_all_called=False) as router:
        yield router


def _invoke(args: list[str], **kwargs: object):
    return CliRunner().invoke(cli, ["session", "send", *args], **kwargs)


def _message(item_id: str, role: str, text: str) -> dict:
    return {
        "id": item_id,
        "type": "message",
        "role": role,
        "content": [{"type": "text", "text": text}],
    }


def test_send_queues_the_message_and_reports(server: respx.MockRouter) -> None:
    """A plain send POSTs the user message and prints the queued session id."""
    route = server.post(f"{_BASE}/v1/sessions/{_SESSION}/events").mock(
        return_value=httpx.Response(202, json={"queued": True, "item_id": "item_new"})
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}/items").mock(
        return_value=httpx.Response(200, json={"data": [], "first_id": None, "last_id": None})
    )

    result = _invoke([_SESSION, "run", "the", "tests"])

    assert result.exit_code == 0, result.output
    assert "queued" in result.stdout
    body = route.calls.last.request.content
    import json as _json

    assert _json.loads(body)["data"]["content"][0]["text"] == "run the tests"


def test_wait_finishes_on_status_not_first_text(server: respx.MockRouter) -> None:  # type: ignore[no-untyped-def]
    """--wait stops on the session going idle and prints the reply after the cursor.

    A stale assistant reply that predates the send must not be printed.
    """
    server.post(f"{_BASE}/v1/sessions/{_SESSION}/events").mock(
        return_value=httpx.Response(202, json={"queued": True})
    )
    # Pre-send cursor probe: newest item is a stale assistant reply "item_stale".
    server.get(f"{_BASE}/v1/sessions/{_SESSION}/items", params={"limit": 1, "order": "desc"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [_message("item_stale", "assistant", "old answer")],
                "first_id": "item_stale",
                "last_id": "item_stale",
            },
        )
    )
    # Session stays running on the first two polls, then goes idle.
    server.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
        side_effect=[
            httpx.Response(200, json={"status": "running"}),
            httpx.Response(200, json={"status": "running"}),
            httpx.Response(200, json={"status": "idle"}),
        ]
    )
    # After the cursor: only the new assistant reply.
    server.get(
        f"{_BASE}/v1/sessions/{_SESSION}/items",
        params={"limit": 1000, "order": "asc", "type": "message", "after": "item_stale"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _message("item_user", "user", "what changed?"),
                    _message("item_reply", "assistant", "the new answer"),
                ],
                "first_id": "item_user",
                "last_id": "item_reply",
            },
        )
    )

    result = _invoke(["--wait", "--timeout", "30", _SESSION, "what", "changed?"])

    assert result.exit_code == 0, result.output
    assert "the new answer" in result.stdout
    # The stale prior reply is never echoed.
    assert "old answer" not in result.stdout


def test_wait_reads_past_a_full_page_of_items(server: respx.MockRouter) -> None:  # type: ignore[no-untyped-def]
    """--wait finds the reply even when the session has more than 100 items.

    The items read uses the max page size (1000) and the post-send cursor, so a
    long transcript's newest assistant reply is still found.
    """
    server.post(f"{_BASE}/v1/sessions/{_SESSION}/events").mock(
        return_value=httpx.Response(202, json={"queued": True})
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}/items", params={"limit": 1, "order": "desc"}).mock(
        return_value=httpx.Response(
            200, json={"data": [], "first_id": "item_150", "last_id": "item_150"}
        )
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
        return_value=httpx.Response(200, json={"status": "idle"})
    )
    # 150 historical items precede the cursor; only item_151 is the new reply.
    many = [_message(f"item_{i}", "user", f"m{i}") for i in range(1, 151)]
    many.append(_message("item_151", "assistant", "the reply after 150 items"))
    server.get(
        f"{_BASE}/v1/sessions/{_SESSION}/items",
        params={"limit": 1000, "order": "asc", "type": "message", "after": "item_150"},
    ).mock(
        return_value=httpx.Response(
            200, json={"data": [many[-1]], "first_id": "item_151", "last_id": "item_151"}
        )
    )

    result = _invoke(["--wait", "--timeout", "30", _SESSION, "summarize"])

    assert result.exit_code == 0, result.output
    assert "the reply after 150 items" in result.stdout


def test_send_error_text_is_about_steering(server: respx.MockRouter) -> None:
    """A refused send reports steering, not 'the session was created'."""
    server.post(f"{_BASE}/v1/sessions/{_SESSION}/events").mock(
        return_value=httpx.Response(403, json={"error": {"message": "nope"}})
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}/items").mock(
        return_value=httpx.Response(200, json={"data": [], "first_id": None})
    )

    result = _invoke([_SESSION, "hello"])

    assert result.exit_code != 0
    assert "session was created" not in result.output
    assert "refused" in result.output or "403" in result.output


def test_wait_times_without_a_reply(server: respx.MockRouter) -> None:  # type: ignore[no-untyped-def]
    """--wait gives up with a clear message when the session never settles."""
    server.post(f"{_BASE}/v1/sessions/{_SESSION}/events").mock(
        return_value=httpx.Response(202, json={"queued": True})
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}/items", params={"limit": 1, "order": "desc"}).mock(
        return_value=httpx.Response(200, json={"data": [], "first_id": None})
    )
    server.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
        return_value=httpx.Response(200, json={"status": "running"})
    )
    server.get(
        f"{_BASE}/v1/sessions/{_SESSION}/items",
        params={"limit": 1000, "order": "asc", "type": "message"},
    ).mock(return_value=httpx.Response(200, json={"data": []}))

    result = _invoke(["--wait", "--timeout", "1", _SESSION, "hi"])

    assert result.exit_code != 0
    assert "did not settle" in result.output or "within 1s" in result.output
