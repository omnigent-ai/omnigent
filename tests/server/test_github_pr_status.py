"""Live PR status for a Factory ticket's pull request pills."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.server import github_pr_status

pytestmark = pytest.mark.asyncio

URL = "https://github.com/example/repo/pull/7"
PR_PATH = "repos/example/repo/pulls/7"
SHA = "0123456789abcdef0123456789abcdef01234567"
RUNS_PATH = f"repos/example/repo/commits/{SHA}/check-runs?per_page=100"
STATUS_PATH = f"repos/example/repo/commits/{SHA}/status"
PUBLIC = github_pr_status.PUBLIC_SCOPE


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    github_pr_status.clear_cache()


def _reader(responses: dict[str, Any]) -> tuple[list[str], Any]:
    calls: list[str] = []

    async def fetch(path: str) -> Any:
        calls.append(path)
        response = responses.get(path)
        if response is None:
            raise github_pr_status.GitHubReadError(path)
        return response

    return calls, fetch


def _pr(**overrides: Any) -> dict[str, Any]:
    base = {"state": "open", "merged_at": None, "draft": False, "head": {"sha": SHA}}
    return base | overrides


async def _one(url: str = URL, *, scope: str = PUBLIC, **kwargs: Any) -> dict[str, Any] | None:
    statuses = await github_pr_status.pull_request_statuses([url], scope=scope, **kwargs)
    return statuses[0] if statuses else None


async def test_open_pr_buckets_check_runs_and_statuses() -> None:
    _, fetch = _reader(
        {
            PR_PATH: _pr(mergeable_state="dirty"),
            RUNS_PATH: {
                "total_count": 3,
                "check_runs": [
                    {"status": "completed", "conclusion": "success"},
                    {"status": "completed", "conclusion": "failure"},
                    {"status": "in_progress", "conclusion": None},
                ],
            },
            STATUS_PATH: {"statuses": [{"state": "error"}, {"state": "success"}]},
        }
    )
    assert await _one(fetch=fetch) == {
        "url": URL,
        "state": "OPEN",
        "is_draft": False,
        "merge_state_status": "DIRTY",
        "checks_supported": True,
        "checks": {"failing": 2, "pending": 1, "total": 5, "partial": False},
    }


async def test_merged_and_closed_prs_skip_ci_reads() -> None:
    merged = _pr(state="closed", merged_at="2026-01-01T00:00:00Z", draft=True)
    calls, fetch = _reader({PR_PATH: merged})
    status = await _one(fetch=fetch)
    assert status is not None and status["state"] == "MERGED"
    assert calls == [PR_PATH]
    github_pr_status.clear_cache()
    _, fetch = _reader({PR_PATH: _pr(state="closed")})
    closed = await _one(fetch=fetch)
    assert closed is not None and closed["state"] == "CLOSED"


async def test_unreadable_ci_is_reported_as_unsupported() -> None:
    _, fetch = _reader({PR_PATH: _pr(draft=True)})
    status = await _one(fetch=fetch)
    assert status is not None
    assert status["is_draft"] is True
    assert status["checks_supported"] is False
    assert status["checks"]["partial"] is True


async def test_unreachable_github_gives_no_status_and_is_cached() -> None:
    calls, fetch = _reader({})
    clock = [100.0]
    assert await _one(fetch=fetch, now=lambda: clock[0]) is None
    assert await _one(fetch=fetch, now=lambda: clock[0]) is None
    assert calls == [PR_PATH]
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one(fetch=fetch, now=lambda: clock[0])
    assert calls == [PR_PATH, PR_PATH]


async def test_only_github_pr_urls_are_read() -> None:
    calls, fetch = _reader({})
    for url in (
        "https://example.com/x",
        "https://gitlab.example.com/a/b/-/merge_requests/1",
        "https://github.com/example/../pull/1",
        "https://github.com/../repo/pull/1",
    ):
        assert await _one(url, fetch=fetch) is None
    assert calls == []


async def test_expired_entries_are_pruned_on_write() -> None:
    _, fetch = _reader({})
    clock = [0.0]
    await _one(fetch=fetch, now=lambda: clock[0])
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one("https://github.com/example/repo/pull/8", fetch=fetch, now=lambda: clock[0])
    assert github_pr_status._cache.keys() == [(PUBLIC, "https://github.com/example/repo/pull/8")]


async def test_each_account_reads_and_caches_its_own_statuses() -> None:
    alice_calls, alice = _reader({PR_PATH: _pr(state="closed")})
    assert (await _one(scope="user:alice", fetch=alice) or {})["state"] == "CLOSED"
    public_calls, public = _reader({})
    # Neither a public read nor another account's sees what Alice's credentials read.
    assert await _one(fetch=public) is None
    assert await _one(scope="user:bob", fetch=public) is None
    assert public_calls == [PR_PATH, PR_PATH] and alice_calls == [PR_PATH]


async def test_reads_go_as_the_viewer_then_without_credentials() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization")))
        if request.url.path == f"/{PR_PATH}" and request.headers.get("Authorization"):
            return httpx.Response(404)
        if request.url.path == f"/{PR_PATH}":
            return httpx.Response(200, json=_pr(state="closed"))
        return httpx.Response(500)

    status = await _one(scope="user:alice", token="t0ken", transport=httpx.MockTransport(handler))
    assert status is not None and status["state"] == "CLOSED"
    assert seen == [(f"/{PR_PATH}", "Bearer t0ken"), (f"/{PR_PATH}", None)]


async def test_viewer_credential_uses_only_the_viewers_own_connection() -> None:
    class Connections:
        def get(self, user_id: str, with_tokens: bool = False) -> Any:
            if user_id != "alice@example.com":
                return None
            return SimpleNamespace(access_token="t0ken", token_expires_at=None)

    off = SimpleNamespace(github_store=None, github_client=None)
    assert await github_pr_status.viewer_credential(off, "alice@example.com") == (PUBLIC, None)
    on = SimpleNamespace(github_store=Connections(), github_client=object())
    assert await github_pr_status.viewer_credential(on, "alice@example.com") == (
        "user:alice@example.com",
        "t0ken",
    )
    assert await github_pr_status.viewer_credential(on, "bob@example.com") == (PUBLIC, None)
