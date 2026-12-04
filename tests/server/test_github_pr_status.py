"""Live PR status for a Factory ticket's and a project board's pull request pills."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import github_pr_status

URL = "https://github.com/example/repo/pull/7"
PR_PATH = "repos/example/repo/pulls/7"
SHA = "0123456789abcdef0123456789abcdef01234567"
RUNS_PATH = f"repos/example/repo/commits/{SHA}/check-runs?per_page=100"
STATUS_PATH = f"repos/example/repo/commits/{SHA}/status?per_page=100"
PUBLIC = github_pr_status.PUBLIC_SCOPE
SYNC_RUNS_PATH = "repos/example/repo/commits/abc123/check-runs?per_page=100"
SYNC_STATUS_PATH = "repos/example/repo/commits/abc123/status"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    github_pr_status.clear_cache()
    yield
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


@pytest.mark.parametrize(
    "combined",
    [
        # A failing context on a page that wasn't read.
        {"state": "success", "total_count": 3, "statuses": [{"state": "success"}]},
        # An overall failure the returned entries don't show.
        {"state": "failure", "total_count": 1, "statuses": [{"state": "success"}]},
        # The same, from a response that leaves its total out.
        {"state": "failure", "statuses": [{"state": "success"}]},
    ],
    ids=["unread-page", "contradicting-state", "contradicting-state-without-total"],
)
async def test_incomplete_commit_statuses_never_read_as_passing(combined: dict[str, Any]) -> None:
    _, fetch = _reader(
        {
            PR_PATH: _pr(),
            RUNS_PATH: {"total_count": 0, "check_runs": []},
            STATUS_PATH: combined,
        }
    )
    status = await _one(fetch=fetch)
    assert status is not None
    assert status["checks"] == {"failing": 0, "pending": 0, "total": 1, "partial": True}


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
    # An account's reads go stale sooner than the shared ones made without credentials.
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one(fetch=fetch, now=lambda: clock[0])
    assert calls == [PR_PATH]
    await _one(scope="user:alice", fetch=fetch, now=lambda: clock[0])
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one(scope="user:alice", fetch=fetch, now=lambda: clock[0])
    assert calls == [PR_PATH, PR_PATH, PR_PATH]
    clock[0] += github_pr_status.PUBLIC_CACHE_TTL_S
    await _one(fetch=fetch, now=lambda: clock[0])
    assert calls == [PR_PATH, PR_PATH, PR_PATH, PR_PATH]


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
    clock[0] += github_pr_status.PUBLIC_CACHE_TTL_S + 1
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


async def test_unknown_conclusions_fail_and_draft_conflicts_show() -> None:
    _, fetch = _reader(
        {
            PR_PATH: _pr(draft=True, mergeable=False, mergeable_state="draft"),
            RUNS_PATH: {
                "total_count": 4,
                "check_runs": [
                    {"status": "completed", "conclusion": "success"},
                    {"status": "completed", "conclusion": "skipped"},
                    {"status": "completed", "conclusion": "neutral"},
                    {"status": "completed", "conclusion": "startup_failure"},
                ],
            },
            STATUS_PATH: {"statuses": []},
        }
    )
    status = await _one(fetch=fetch)
    assert status is not None and status["merge_state_status"] == "DIRTY"
    assert status["checks"] == {"failing": 1, "pending": 0, "total": 4, "partial": False}


def _github(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_reads_go_as_the_viewer_then_publicly_only_when_the_token_cant_see() -> None:
    seen: list[tuple[str, str | None]] = []
    answers = {"Bearer hidden": 404, "Bearer forbidden": 403, "Bearer broken": 502}

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append((request.url.path, auth))
        if request.url.path != f"/{PR_PATH}":
            return httpx.Response(500)
        if auth == "Bearer limited":
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
        if auth is not None:
            return httpx.Response(answers[auth])
        return httpx.Response(200, json=_pr(state="closed"))

    hidden = await _one(scope="user:a", token="hidden", transport=_github(handler))
    assert hidden is not None and hidden["state"] == "CLOSED"
    assert seen == [(f"/{PR_PATH}", "Bearer hidden"), (f"/{PR_PATH}", None)]
    # A 403 that isn't a rate limit, such as an App without checks access, reads publicly too.
    seen.clear()
    forbidden = await _one(scope="user:c", token="forbidden", transport=_github(handler))
    assert forbidden is not None and seen[-1] == (f"/{PR_PATH}", None)
    # A GitHub error isn't retried without credentials, which would spend the shared allowance.
    seen.clear()
    assert await _one(scope="user:b", token="broken", transport=_github(handler)) is None
    assert seen == [(f"/{PR_PATH}", "Bearer broken")]
    # Nor is the account's own rate limit.
    seen.clear()
    assert await _one(scope="user:d", token="limited", transport=_github(handler)) is None
    assert seen == [(f"/{PR_PATH}", "Bearer limited")]


async def test_a_spent_public_allowance_pauses_public_reads_until_it_resets() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}
        return httpx.Response(403, headers=headers)

    urls = [f"https://github.com/example/repo/pull/{number}" for number in range(1, 11)]
    statuses = await github_pr_status.pull_request_statuses(
        urls, scope=PUBLIC, transport=_github(handler)
    )
    # Reads queued behind the refused ones don't go out, and later views send none.
    assert statuses == [] and len(seen) <= github_pr_status._CONCURRENT_READS
    sent = len(seen)
    other = "https://github.com/example/other/pull/1"
    assert await _one(other, transport=_github(handler)) is None
    assert len(seen) == sent


async def test_a_secondary_rate_limit_pauses_public_reads_for_its_retry_after() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(403, headers={"retry-after": "60"})

    assert await _one(transport=_github(handler)) is None
    assert (
        await _one("https://github.com/example/other/pull/1", transport=_github(handler)) is None
    )
    assert seen == [f"/{PR_PATH}"]


class _Connections:
    """Stored GitHub connections; a refresh would need a client, which none of these get."""

    def __init__(self, **connections: Any) -> None:
        self.connections = connections

    def get(self, user_id: str, with_tokens: bool = False) -> Any:
        return self.connections.get(user_id)


def _connection(token: str, github_user_id: int, expires_at: int | None = None) -> Any:
    return SimpleNamespace(
        access_token=token, token_expires_at=expires_at, github_user_id=github_user_id
    )


async def test_viewer_credential_uses_the_viewers_own_unexpired_token_unrefreshed() -> None:
    store = _Connections(
        alice=_connection("t0ken", 11),
        local=_connection("l0cal", 12),
        bob=_connection("expired", 13, expires_at=1),
    )
    off = SimpleNamespace(github_store=None)
    assert await github_pr_status.viewer_credential(off, "alice") == (PUBLIC, None)
    on = SimpleNamespace(github_store=store)
    assert await github_pr_status.viewer_credential(on, "alice") == (
        "user:alice:github:11",
        "t0ken",
    )
    # A single-user server's caller reads as its local connection.
    assert await github_pr_status.viewer_credential(on, None) == ("user:local:github:12", "l0cal")
    # An expired token reads publicly rather than being refreshed here.
    assert await github_pr_status.viewer_credential(on, "bob") == (PUBLIC, None)
    assert await github_pr_status.viewer_credential(on, "carol") == (PUBLIC, None)


def _sync_reader(responses: dict[str, Any]) -> tuple[list[str], Any]:
    calls: list[str] = []

    def fetch(path: str) -> Any:
        calls.append(path)
        response = responses.get(path)
        if response is None:
            raise OmnigentError("unreachable", code=ErrorCode.RUNNER_UNAVAILABLE)
        return response

    return calls, fetch


def _sync_pr(**overrides: Any) -> dict[str, Any]:
    base = {"state": "open", "merged_at": None, "draft": False, "head": {"sha": "abc123"}}
    return base | overrides


def test_sync_open_pr_buckets_check_runs_and_statuses() -> None:
    _, fetch = _sync_reader(
        {
            PR_PATH: _sync_pr(mergeable_state="dirty"),
            SYNC_RUNS_PATH: {
                "total_count": 3,
                "check_runs": [
                    {"status": "completed", "conclusion": "success"},
                    {"status": "completed", "conclusion": "failure"},
                    {"status": "in_progress", "conclusion": None},
                ],
            },
            SYNC_STATUS_PATH: {"statuses": [{"state": "error"}, {"state": "success"}]},
        }
    )
    assert github_pr_status.pull_request_status(URL, fetch=fetch) == {
        "url": URL,
        "state": "OPEN",
        "is_draft": False,
        "merge_state_status": "DIRTY",
        "checks_supported": True,
        "checks": {"failing": 2, "pending": 1, "total": 5, "partial": False},
        "additions": None,
        "deletions": None,
    }


def test_merged_pr_skips_ci_reads() -> None:
    merged = _sync_pr(state="closed", merged_at="2026-01-01T00:00:00Z", additions=12, deletions=4)
    calls, fetch = _sync_reader({PR_PATH: merged})
    status = github_pr_status.pull_request_status(URL, fetch=fetch)
    assert status is not None and status["state"] == "MERGED"
    assert (status["additions"], status["deletions"]) == (12, 4)
    assert calls == [PR_PATH]


def test_sync_unreadable_ci_is_reported_as_unsupported() -> None:
    _, fetch = _sync_reader({PR_PATH: _sync_pr(draft=True)})
    status = github_pr_status.pull_request_status(URL, fetch=fetch)
    assert status is not None
    assert status["is_draft"] is True
    assert status["checks_supported"] is False
    assert status["checks"]["partial"] is True


def test_sync_unreachable_github_gives_no_status_and_is_cached() -> None:
    calls, fetch = _sync_reader({})
    clock = [100.0]
    assert github_pr_status.pull_request_status(URL, fetch=fetch, now=lambda: clock[0]) is None
    assert github_pr_status.pull_request_status(URL, fetch=fetch, now=lambda: clock[0]) is None
    assert calls == [PR_PATH]
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    github_pr_status.pull_request_status(URL, fetch=fetch, now=lambda: clock[0])
    assert calls == [PR_PATH, PR_PATH]


def test_a_non_pr_url_gives_no_status() -> None:
    calls, fetch = _sync_reader({})
    assert github_pr_status.pull_request_status("https://example.com/x", fetch=fetch) is None
    assert calls == []


def test_sync_expired_entries_are_pruned_on_write() -> None:
    _, fetch = _sync_reader({})
    clock = [0.0]
    github_pr_status.pull_request_status(URL, fetch=fetch, now=lambda: clock[0])
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    github_pr_status.pull_request_status(
        "https://github.com/example/repo/pull/8", fetch=fetch, now=lambda: clock[0]
    )
    assert set(github_pr_status._sync_cache) == {"https://github.com/example/repo/pull/8"}
