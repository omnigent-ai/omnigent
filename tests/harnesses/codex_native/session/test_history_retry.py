"""Codex resume recovers from temporary history read failures without losing items."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click
import httpx
import pytest

from omnigent.cli_auth import open_server_client
from omnigent.harnesses.codex_native import main as codex_native
from omnigent.util import http_retry
from tests._helpers.silent_http import silent_http_server
from tests.harnesses.codex_native.session._support import _write_source_rollout

_THREAD_ID = "019e96aa-0be2-7343-8d3b-6f914d60936b"


@pytest.fixture
def retry_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(codex_native, "_codex_history_retry_sleep", sleep)
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: high / 2)
    return slept


@pytest.mark.parametrize("failure", [429, 499, 500, 502, 503, 504, "transport"])
async def test_history_retries_only_the_failed_page(
    retry_sleeps: list[float], failure: int | str
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200, json={"data": [{"id": "first"}], "has_more": True, "last_id": "first"}
            )
        if len(requests) == 2:
            if failure == "transport":
                raise httpx.ReadError("connection dropped", request=request)
            assert isinstance(failure, int)
            return httpx.Response(failure, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"data": [{"id": "last"}], "has_more": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        items = await codex_native._fetch_all_session_items_for_codex_resume(client, "conv_codex")

    assert items == [{"id": "first"}, {"id": "last"}]
    assert [r.url.params.get("after") for r in requests] == [None, "first", "first"]
    assert all(r.url.path == "/v1/sessions/conv_codex/items" for r in requests)
    assert retry_sleeps == ([0.75] if failure == "transport" else [2.25])


async def test_transport_exhaustion_preserves_the_last_cause(retry_sleeps: list[float]) -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        raise httpx.ReadError("connection dropped", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        with pytest.raises(
            codex_native._CodexResumeHistoryUnavailableError, match="connection dropped"
        ) as error:
            await codex_native._fetch_all_session_items_for_codex_resume(client, "conv_codex")

    assert isinstance(error.value.__cause__, httpx.ReadError)
    assert calls == 3
    assert retry_sleeps == [0.75, 1.5]


@pytest.mark.parametrize("local_state", ["valid", "missing", "invalid"])
@pytest.mark.parametrize("status", [429, 499, 500, 502, 503, 504])
@pytest.mark.parametrize(
    ("retry_after", "attempts", "delays"),
    [(None, 3, [0.75, 1.5]), ("3600", 1, [])],
)
async def test_persistent_failure_uses_only_valid_local_history(
    tmp_path: Path,
    retry_sleeps: list[float],
    local_state: str,
    status: int,
    retry_after: str | None,
    attempts: int,
    delays: list[float],
) -> None:
    codex_home = tmp_path / "codex-home"
    existing = None
    before = None
    if local_state != "missing":
        existing = _write_source_rollout(
            codex_home=codex_home, thread_id=_THREAD_ID, source_cwd="/local/fallback"
        )
        if local_state == "invalid":
            existing.write_text("not json\n")
        before = existing.read_bytes()
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            headers={} if retry_after is None else {"Retry-After": retry_after},
            json={"error": "Too many requests"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        resume = codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=_THREAD_ID,
            codex_home=codex_home,
            workspace=tmp_path / "workspace",
            model_provider="test_provider",
            codex_path=None,
        )
        if local_state == "valid":
            assert await resume == existing
        else:
            with pytest.raises(
                codex_native._CodexResumeHistoryUnavailableError, match=str(status)
            ):
                await resume

    assert calls == attempts
    assert retry_sleeps == delays
    if existing is not None:
        assert existing.read_bytes() == before
    else:
        assert not list(codex_home.glob("sessions/**/*.jsonl"))


async def test_silent_server_falls_back_on_a_runner_client(
    tmp_path: Path, retry_sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the page bound shrinks; the client never times out reads, like the runner's.
    monkeypatch.setattr(codex_native, "_RESUME_HISTORY_PAGE_TIMEOUT", httpx.Timeout(5.0, read=0.2))
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home, thread_id=_THREAD_ID, source_cwd="/local/fallback"
    )

    async with (
        silent_http_server() as server,
        open_server_client(server.base_url, timeout=httpx.Timeout(5.0, read=None)) as client,
        asyncio.timeout(10),
    ):
        resume = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=_THREAD_ID,
            codex_home=codex_home,
            workspace=tmp_path / "workspace",
            model_provider="test_provider",
            codex_path=None,
        )

    assert resume == existing
    assert len(server.request_lines) == codex_native._CODEX_HISTORY_FETCH_ATTEMPTS
    assert retry_sleeps == [0.75, 1.5]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
async def test_permanent_rejection_does_not_retry_or_fall_back(
    tmp_path: Path, retry_sleeps: list[float], status: int
) -> None:
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home, thread_id=_THREAD_ID, source_cwd="/local/fallback"
    )
    before = existing.read_bytes()
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, headers={"Retry-After": "2"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException, match=str(status)) as error:
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id=_THREAD_ID,
                codex_home=codex_home,
                workspace=tmp_path / "workspace",
                model_provider="test_provider",
                codex_path=None,
            )

    assert not isinstance(error.value, codex_native._CodexResumeHistoryUnavailableError)
    assert calls == 1
    assert retry_sleeps == []
    assert existing.read_bytes() == before


@pytest.mark.parametrize("failure", [429, 499, 503, "transport"])
async def test_cancellation_during_backoff_stops_retrying(
    monkeypatch: pytest.MonkeyPatch, failure: int | str
) -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failure == "transport":
            raise httpx.ReadError("connection dropped", request=request)
        assert isinstance(failure, int)
        return httpx.Response(failure)

    async def cancel(delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(codex_native, "_codex_history_retry_sleep", cancel)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        with pytest.raises(asyncio.CancelledError):
            await codex_native._fetch_all_session_items_for_codex_resume(client, "conv_codex")

    assert calls == 1
