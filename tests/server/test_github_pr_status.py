"""Live PR status for a Factory ticket's pull request pills."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.server import github_pr_status

pytestmark = pytest.mark.asyncio

URL = "https://github.com/example/repo/pull/7"
PR_PATH = "repos/example/repo/pulls/7"
SHA = "0123456789abcdef0123456789abcdef01234567"
RUNS_PATH = f"repos/example/repo/commits/{SHA}/check-runs?per_page=100"
STATUS_PATH = f"repos/example/repo/commits/{SHA}/status?per_page=100"
PUBLIC = github_pr_status.PUBLIC_SCOPE
#: How GitHub words a secondary rate limit, which some answers give only in the body.
SECONDARY_LIMIT = {"message": "You have exceeded a secondary rate limit."}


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
            raise github_pr_status.ProviderReadError(path)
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


async def test_inaccessible_github_is_cached_until_each_scopes_ttl() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    clock = [100.0]
    unavailable = {"url": URL, "availability": "unavailable", "reason": "inaccessible"}
    assert await _one(transport=transport, now=lambda: clock[0]) == unavailable
    assert await _one(transport=transport, now=lambda: clock[0]) == unavailable
    assert calls == [f"/{PR_PATH}"]
    # An account's reads go stale sooner than the shared ones made without credentials.
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one(transport=transport, now=lambda: clock[0])
    assert calls == [f"/{PR_PATH}"]
    await _one(scope="user:alice", transport=transport, now=lambda: clock[0])
    clock[0] += github_pr_status.CACHE_TTL_S + 1
    await _one(scope="user:alice", transport=transport, now=lambda: clock[0])
    assert calls == [f"/{PR_PATH}"] * 3
    clock[0] += github_pr_status.PUBLIC_CACHE_TTL_S
    await _one(transport=transport, now=lambda: clock[0])
    assert calls == [f"/{PR_PATH}"] * 4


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


async def test_reads_past_the_deadline_stop_uncached_and_the_finished_ones_show() -> None:
    slow_url = "https://github.com/example/repo/pull/8"
    slow_path = "repos/example/repo/pulls/8"
    calls: list[str] = []
    hang = True
    stopped = asyncio.Event()

    async def fetch(path: str) -> Any:
        calls.append(path)
        if path == PR_PATH:
            return _pr(state="closed")
        if path == slow_path:
            return _pr()
        # The open PR's CI is still being read at the deadline.
        if path == RUNS_PATH and hang:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return {"total_count": 0, "check_runs": []} if path == RUNS_PATH else {"statuses": []}

    statuses = await github_pr_status.pull_request_statuses(
        [URL, slow_url], scope=PUBLIC, fetch=fetch, deadline_s=0.01
    )
    assert [status["url"] for status in statuses] == [URL, slow_url]
    assert statuses[1] == {
        "url": slow_url,
        "availability": "unavailable",
        "reason": "timeout",
    }
    assert stopped.is_set()
    # A stopped read isn't cached: the next view reads it again.
    hang = False
    statuses = await github_pr_status.pull_request_statuses(
        [URL, slow_url], scope=PUBLIC, fetch=fetch
    )
    assert [status["url"] for status in statuses] == [URL, slow_url]
    assert calls.count(slow_path) == 2 and calls.count(PR_PATH) == 1


async def test_a_batch_reads_a_few_prs_at_a_time_each_through_its_ci() -> None:
    count = github_pr_status._CONCURRENT_READS + 1
    urls = [f"https://github.com/example/repo/pull/{number}" for number in range(1, count + 1)]
    calls: list[str] = []

    async def fetch(path: str) -> Any:
        calls.append(path)
        if "/pulls/" in path:
            return _pr()
        return {"total_count": 0, "check_runs": []} if "check-runs" in path else {"statuses": []}

    statuses = await github_pr_status.pull_request_statuses(urls, scope=PUBLIC, fetch=fetch)
    assert len(statuses) == count
    # CI is read before the last PR starts, so a deadline keeps the PRs that finished.
    assert calls.index(RUNS_PATH) < calls.index(f"repos/example/repo/pulls/{count}")


async def test_a_cached_status_shows_while_slow_reads_hold_every_slot() -> None:
    _, fast = _reader({PR_PATH: _pr(state="closed")})
    await _one(fetch=fast)

    async def slow(path: str) -> Any:
        await asyncio.Event().wait()

    slow_urls = [
        f"https://github.com/example/repo/pull/{number}"
        for number in range(100, 100 + github_pr_status._CONCURRENT_READS)
    ]
    statuses = await github_pr_status.pull_request_statuses(
        [*slow_urls, URL], scope=PUBLIC, fetch=slow, deadline_s=0.01
    )
    assert [status["url"] for status in statuses] == [*slow_urls, URL]
    assert all(status["reason"] == "timeout" for status in statuses[:-1])
    assert statuses[-1]["state"] == "CLOSED"


async def test_an_unexpected_read_error_stops_the_other_reads() -> None:
    stopped = asyncio.Event()

    async def fetch(path: str) -> Any:
        if path == PR_PATH:
            raise RuntimeError("bug")
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(ExceptionGroup):
        await github_pr_status.pull_request_statuses(
            [URL, "https://github.com/example/repo/pull/8"], scope=PUBLIC, fetch=fetch
        )
    assert stopped.is_set()


async def test_an_answer_that_cant_be_classified_fails_only_its_own_pr() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/{PR_PATH}":
            return httpx.Response(200, json={"errors": ["unexpected"]})
        return httpx.Response(200, json=_pr(state="closed"))

    other = "https://github.com/example/repo/pull/8"
    statuses = await github_pr_status.pull_request_statuses(
        [URL, other], scope=PUBLIC, transport=_github(handler)
    )
    assert [(status["url"], status.get("reason"), status.get("state")) for status in statuses] == [
        (URL, "provider_error", None),
        (other, None, "CLOSED"),
    ]


async def test_each_account_reads_and_caches_its_own_statuses() -> None:
    alice_calls, alice = _reader({PR_PATH: _pr(state="closed")})
    assert (await _one(scope="user:alice", fetch=alice) or {})["state"] == "CLOSED"
    public_calls, public = _reader({})
    # Neither a public read nor another account's sees what Alice's credentials read.
    assert (await _one(fetch=public) or {})["availability"] == "unavailable"
    assert (await _one(scope="user:bob", fetch=public) or {})["availability"] == "unavailable"
    assert public_calls == [PR_PATH, PR_PATH] and alice_calls == [PR_PATH]


@pytest.mark.parametrize(
    ("batch_count", "duplicate_count"), [(1, 3), (3, 1)], ids=["same-batch", "separate-batches"]
)
@pytest.mark.parametrize("expired", [False, True], ids=["cold", "expired"])
async def test_concurrent_status_polls_share_one_github_read_set(
    batch_count: int, duplicate_count: int, expired: bool
) -> None:
    calls, reader = _reader(
        {
            PR_PATH: _pr(),
            RUNS_PATH: {"total_count": 0, "check_runs": []},
            STATUS_PATH: {"statuses": []},
        }
    )
    if expired:
        await _one(fetch=reader, now=lambda: 0.0)
        calls.clear()
    started = asyncio.Event()
    release = asyncio.Event()

    async def fetch(path: str) -> Any:
        if path == PR_PATH:
            started.set()
            await release.wait()
        return await reader(path)

    batches = [
        asyncio.create_task(
            github_pr_status.pull_request_statuses(
                [URL] * duplicate_count,
                scope=PUBLIC,
                fetch=fetch,
                now=lambda: github_pr_status.PUBLIC_CACHE_TTL_S + 1,
            )
        )
        for _ in range(batch_count)
    ]
    await started.wait()
    release.set()
    statuses = await asyncio.gather(*batches)
    expected = {
        "url": URL,
        "state": "OPEN",
        "is_draft": False,
        "merge_state_status": None,
        "checks_supported": True,
        "checks": {"failing": 0, "pending": 0, "total": 0, "partial": False},
    }
    assert statuses == [[expected] * duplicate_count] * batch_count
    assert calls == [PR_PATH, RUNS_PATH, STATUS_PATH]
    assert len(github_pr_status._status_locks) == 0


@pytest.mark.parametrize(
    ("other_workspace", "other_scope"),
    [(2, "user:alice"), (1, "user:bob"), (1, PUBLIC)],
    ids=["workspace", "account", "public"],
)
async def test_concurrent_status_polls_keep_viewer_scopes_independent(
    other_workspace: int, other_scope: str
) -> None:
    both_started = asyncio.Barrier(2)

    async def read(workspace_id: int, scope: str, merged: bool) -> dict[str, Any] | None:
        async def fetch(path: str) -> Any:
            assert path == PR_PATH
            await both_started.wait()
            return _pr(state="closed", merged_at="2026-01-01T00:00:00Z" if merged else None)

        with workspace_scope(workspace_id):
            return await _one(scope=scope, fetch=fetch, deadline_s=1.0)

    try:
        first, second = await asyncio.gather(
            read(1, "user:alice", True), read(other_workspace, other_scope, False)
        )
        assert (first or {})["state"] == "MERGED"
        assert (second or {})["state"] == "CLOSED"
    finally:
        for workspace_id in (1, 2):
            with workspace_scope(workspace_id):
                github_pr_status.clear_cache()


@pytest.mark.parametrize("leader_expires", [True, False], ids=["leader", "follower"])
async def test_a_status_poll_deadline_does_not_strand_other_readers(leader_expires: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls, reader = _reader({PR_PATH: _pr(state="closed")})

    async def slow(path: str) -> Any:
        started.set()
        await release.wait()
        return await reader(path)

    leader = asyncio.create_task(_one(fetch=slow, deadline_s=0.01 if leader_expires else 1.0))
    await started.wait()
    follower = asyncio.create_task(_one(fetch=reader, deadline_s=1.0 if leader_expires else 0.01))
    try:
        expired = await (leader if leader_expires else follower)
        assert expired == {"url": URL, "availability": "unavailable", "reason": "timeout"}
        release.set()
        completed = await (follower if leader_expires else leader)
        assert (completed or {})["state"] == "CLOSED"
        assert calls == [PR_PATH]
    finally:
        release.set()
        await asyncio.gather(leader, follower, return_exceptions=True)


async def test_a_cancelled_status_fill_leaves_the_next_read_free_to_retry() -> None:
    entered = asyncio.Event()

    async def blocked(path: str) -> Any:
        entered.set()
        await asyncio.Event().wait()

    filling = asyncio.create_task(_one(fetch=blocked))
    await entered.wait()
    filling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await filling

    calls, fetch = _reader({PR_PATH: _pr(state="closed")})
    result = await _one(fetch=fetch)
    assert result is not None and result["state"] == "CLOSED"
    assert calls == [PR_PATH]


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
    assert (await _one(scope="user:b", token="broken", transport=_github(handler)) or {})[
        "availability"
    ] == "unavailable"
    assert seen == [(f"/{PR_PATH}", "Bearer broken")]
    # Nor is the account's own rate limit.
    seen.clear()
    assert (await _one(scope="user:d", token="limited", transport=_github(handler)) or {})[
        "availability"
    ] == "unavailable"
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
    assert [status["url"] for status in statuses] == urls
    assert all(status["reason"] == "rate_limited" for status in statuses)
    assert len(seen) <= github_pr_status._CONCURRENT_READS
    sent = len(seen)
    other = "https://github.com/example/other/pull/1"
    assert (await _one(other, transport=_github(handler)) or {})["reason"] == "rate_limited"
    assert len(seen) == sent


async def test_a_secondary_rate_limit_pauses_public_reads_for_its_retry_after() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(403, headers={"retry-after": "60"})

    assert (await _one(transport=_github(handler)) or {})["availability"] == "unavailable"
    assert (
        await _one("https://github.com/example/other/pull/1", transport=_github(handler)) or {}
    )["availability"] == "unavailable"
    assert seen == [f"/{PR_PATH}"]


@pytest.mark.parametrize(
    ("status_code", "headers", "pause_s"),
    [
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1120"}, 120.0),
        (403, {"retry-after": "120"}, 120.0),
        (403, {"x-ratelimit-remaining": "4999", "x-ratelimit-reset": "1120"}, 60.0),
        (429, {"retry-after": "120"}, 120.0),
        (429, {}, 60.0),
        (429, {"retry-after": "invalid"}, 60.0),
        (429, {"retry-after": "nan"}, 60.0),
        (429, {"retry-after": "inf"}, 60.0),
        (429, {"retry-after": "-1"}, 60.0),
        (429, {"retry-after": "99999"}, 3600.0),
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "999"}, 60.0),
    ],
    ids=[
        "primary",
        "secondary",
        "body-only",
        "too-many-requests",
        "missing",
        "invalid",
        "nan",
        "infinite",
        "negative",
        "bounded",
        "expired",
    ],
)
async def test_authenticated_polls_wait_for_the_accounts_rate_limit_then_resume(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    headers: dict[str, str],
    pause_s: float,
) -> None:
    monkeypatch.setattr(github_pr_status.time, "time", lambda: 1000.0)
    clock = [50.0]
    limited = True
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer example-token"
        return (
            httpx.Response(status_code, headers=headers, json=SECONDARY_LIMIT)
            if limited
            else httpx.Response(200, json=_pr(state="closed"))
        )

    kwargs = {
        "scope": "user:alice",
        "token": "example-token",
        "transport": _github(handler),
        "now": lambda: clock[0],
    }
    assert (await _one(**kwargs) or {})["reason"] == "rate_limited"
    limited = False
    clock[0] = 50.0 + pause_s - 0.001
    other = "https://github.com/example/other/pull/8"
    assert (await _one(other, **kwargs) or {})["reason"] == "rate_limited"
    assert seen == [f"/{PR_PATH}"]
    clock[0] = 50.0 + pause_s
    assert (await _one(**kwargs) or {})["state"] == "CLOSED"
    assert seen == [f"/{PR_PATH}"] * 2


async def test_authenticated_rate_limits_stop_queued_and_later_dependency_reads() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(429, headers={"retry-after": "120"})

    urls = [f"https://github.com/example/repo/pull/{number}" for number in range(1, 11)]
    kwargs = {"scope": "user:alice", "token": "example-token", "transport": _github(handler)}
    statuses = await github_pr_status.pull_request_statuses(urls, **kwargs)
    assert [status["url"] for status in statuses] == urls
    assert all(status["reason"] == "rate_limited" for status in statuses)
    assert len(seen) <= github_pr_status._CONCURRENT_READS
    sent = len(seen)
    assert (await _one(**kwargs) or {})["reason"] == "rate_limited"
    assert len(seen) == sent


@pytest.mark.parametrize(
    ("other_workspace", "other_scope", "other_token"),
    [(2, "user:alice", "reader"), (1, "user:bob", "reader"), (1, PUBLIC, None)],
    ids=["workspace", "account", "public"],
)
async def test_an_accounts_rate_limit_does_not_pause_other_readers(
    other_workspace: int, other_scope: str, other_token: str | None
) -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append(auth)
        return (
            httpx.Response(429, headers={"retry-after": "120"})
            if auth == "Bearer limited"
            else httpx.Response(200, json=_pr(state="closed"))
        )

    transport = _github(handler)
    try:
        with workspace_scope(1):
            assert (await _one(scope="user:alice", token="limited", transport=transport) or {})[
                "reason"
            ] == "rate_limited"
        with workspace_scope(other_workspace):
            result = await _one(scope=other_scope, token=other_token, transport=transport)
            assert result is not None and result["state"] == "CLOSED"
        with workspace_scope(1):
            assert (await _one(scope="user:alice", token="limited", transport=transport) or {})[
                "reason"
            ] == "rate_limited"
        assert seen == ["Bearer limited", f"Bearer {other_token}" if other_token else None]
    finally:
        for workspace_id in (1, 2):
            with workspace_scope(workspace_id):
                github_pr_status.clear_cache()


@pytest.mark.parametrize("status_code", [401, 403, 404, 502])
async def test_non_rate_limit_failures_do_not_pause_the_accounts_other_reads(
    status_code: int,
) -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append(auth)
        return (
            httpx.Response(status_code) if auth else httpx.Response(200, json=_pr(state="closed"))
        )

    transport = _github(handler)
    for url in (URL, "https://github.com/example/other/pull/8"):
        status = await _one(url, scope="user:alice", token="example-token", transport=transport)
        assert status is not None
        if status_code == 502:
            assert status["reason"] == "provider_error"
        else:
            assert status["state"] == "CLOSED"
    expected = ["Bearer example-token"] if status_code == 502 else ["Bearer example-token", None]
    assert seen == expected * 2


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
