"""Live state and CI of GitHub pull requests, read-only and briefly cached.

Feeds the status pills on a Factory ticket's pull request links. Reads use the
viewer's own connected GitHub account when they have one, then GitHub's public API
without credentials, and each account's results are cached apart, so nobody sees
a status read with someone else's credentials. Unreadable PRs carry an unavailable
marker rather than disappearing from a partial answer.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from weakref import WeakValueDictionary

import httpx
from cachetools import LRUCache

from omnigent.db.utils import now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.git_providers.github_host import DEFAULT_HOST
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.github_identity import configured_github_host

#: How long an account's read is reused: a glance, not a feed.
CACHE_TTL_S = 60.0
#: Reads without credentials share the server's small hourly allowance, so they last longer.
PUBLIC_CACHE_TTL_S = 300.0
#: Cache scope of reads made without credentials, which every viewer may share.
PUBLIC_SCOPE = "public"
_FETCH_TIMEOUT_S = 6.0
#: Longest a whole batch reads; the PRs read in time keep their status.
STATUS_DEADLINE_S = 15.0
_CONCURRENT_READS = 4
_API_BASE = "https://api.github.com/"
# GitHub's owner and repository names; a dot-only name would leave the repository's path.
_PR_URL = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>(?!\.+/)[A-Za-z0-9_.-]+)"
    r"/pull/(?P<number>[1-9][0-9]*)$"
)
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Any other conclusion of a completed run, including ones GitHub adds later, is a failure.
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_FAILED_STATES = frozenset({"failure", "error"})
_NO_CHECKS = {"failing": 0, "pending": 0, "total": 0, "partial": False}
# Reads a token may not see are retried without one; errors and rate limits aren't.
_RETRY_PUBLIC = frozenset({401, 403, 404})
#: Longest pause GitHub's rate-limit headers may set.
_PAUSE_MAX_S = 3600.0
_AUTHENTICATED_RATE_LIMIT_PAUSE_S = 60.0

_cache: WorkspaceScopedCache[tuple[str, str], tuple[float, dict[str, Any] | None]] = (
    WorkspaceScopedCache(lambda: LRUCache(maxsize=4096))
)
_status_locks: WorkspaceScopedCache[tuple[asyncio.AbstractEventLoop, str, str], asyncio.Lock] = (
    WorkspaceScopedCache(WeakValueDictionary)
)
#: How long an account's merge-check reads stop after GitHub refuses its token.
ACCOUNT_PAUSE_S = 900.0
#: Settled PRs remembered so merge checks never read them again; about 100 bytes each.
SETTLED_MAX = 4096
# Until when each account's merge-check reads are paused, on the caller's clock.
_account_paused_until: WorkspaceScopedCache[str, float] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
# GitHub's retry window applies to the account's later polls and other PRs too.
_authenticated_rate_limited_until: WorkspaceScopedCache[str, float] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
# PRs closed unmerged or merged long ago, whose state a merge check no longer needs.
_settled: WorkspaceScopedCache[str, bool] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=SETTLED_MAX)
)
# Until when GitHub has refused the server's reads without credentials, in epoch seconds.
# The allowance is the server's own, whichever workspace spent it.
_public_paused_until = 0.0

#: Reads one GitHub REST path, raising :class:`GitHubReadError` when it can't.
Fetch = Callable[[str], Awaitable[Any]]


class GitHubReadError(Exception):
    """GitHub didn't answer a read."""

    def __init__(self, path: str, *, reason: str = "provider_error") -> None:
        super().__init__(path)
        self.reason = reason


def is_github_pull_request(url: str) -> bool:
    """Whether *url* is a GitHub pull request this module can read."""
    return _PR_URL.match(url) is not None


async def viewer_credential(app_state: Any, user_id: str | None) -> tuple[str, str | None]:
    """The cache scope and token for reads as *user_id*'s connected GitHub account.

    The stored token is used as it is and never refreshed here. Without the server's
    GitHub integration, a connection or an unexpired token, reads go without
    credentials under :data:`PUBLIC_SCOPE`.

    :returns: ``(scope, token)``; *token* is ``None`` for unauthenticated reads.
    """
    store = getattr(app_state, "github_store", None)
    if store is None:
        return PUBLIC_SCOPE, None
    # These reads go to github.com's API; another host's token must never be sent there.
    if configured_github_host(getattr(app_state, "github_config", None)) != DEFAULT_HOST:
        return PUBLIC_SCOPE, None
    user = user_id if user_id is not None else RESERVED_USER_LOCAL
    connection = await asyncio.to_thread(store.get, user, with_tokens=True)
    if connection is None or not connection.access_token:
        return PUBLIC_SCOPE, None
    expires_at = connection.token_expires_at
    if expires_at is not None and expires_at <= now_epoch():
        return PUBLIC_SCOPE, None
    # Reconnecting another GitHub account starts a new scope, never reading the last one's.
    return f"user:{user}:github:{connection.github_user_id}", connection.access_token


def _rate_limited(response: httpx.Response) -> bool:
    """A primary (no requests left) or secondary (``retry-after``) rate limit."""
    if response.status_code not in (403, 429):
        return False
    headers = response.headers
    return (
        response.status_code == 429
        or headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in headers
    )


def _rate_limit_pause_s(response: httpx.Response, *, epoch_now: float, fallback_s: float) -> float:
    """Bound a provider cooldown, falling back when its timing cannot pause reads."""
    try:
        if "retry-after" in response.headers:
            pause = float(response.headers["retry-after"])
        else:
            pause = float(response.headers.get("x-ratelimit-reset", "")) - epoch_now
    except ValueError:
        pause = fallback_s
    if not math.isfinite(pause) or pause <= 0:
        pause = fallback_s
    return min(pause, _PAUSE_MAX_S)


def _pause_public(response: httpx.Response) -> None:
    global _public_paused_until
    now = time.time()
    pause = _rate_limit_pause_s(response, epoch_now=now, fallback_s=PUBLIC_CACHE_TTL_S)
    _public_paused_until = max(_public_paused_until, now + pause)


def account_paused(scope: str, now: float) -> bool:
    """Whether merge checks for *scope*'s account are paused at *now*."""
    return now < _account_paused_until.get(scope, float("-inf"))


def _pause_account(scope: str, response: httpx.Response, now: float) -> None:
    try:
        retry_after = float(response.headers.get("retry-after", "0"))
    except ValueError:
        retry_after = 0.0
    pause = min(max(ACCOUNT_PAUSE_S, retry_after), _PAUSE_MAX_S)
    _account_paused_until[scope] = max(_account_paused_until.get(scope, now), now + pause)


def is_settled(url: str) -> bool:
    """Whether *url* last read as closed unmerged or merged long ago."""
    return _settled.get(url, False)


def mark_settled(url: str) -> None:
    """Remember that a merge check never needs to read *url* again."""
    _settled[url] = True


def _client_fetch(
    client: httpx.AsyncClient,
    token: str | None,
    *,
    scope: str,
    public_fallback: bool = True,
    paused_scope: str | None = None,
    now: Callable[[], float] = time.monotonic,
) -> Fetch:
    """Read paths as *token*'s account, then without credentials when it can't see them.

    Rate limits pause authenticated reads under *scope* across batches.
    With *public_fallback* off, it never reads without credentials. With *paused_scope*,
    a 403 or 429 on the token pauses that account's reads for :data:`ACCOUNT_PAUSE_S`.
    """
    accept = {"Accept": "application/vnd.github+json"}
    reads = asyncio.Semaphore(_CONCURRENT_READS)

    async def get(path: str, headers: dict[str, str], *, public: bool) -> httpx.Response | None:
        async with reads:
            # Checked as each read starts, so reads queued behind a refused one don't go out.
            if public and time.time() < _public_paused_until:
                raise GitHubReadError(path, reason="rate_limited")
            if not public and now() < _authenticated_rate_limited_until.get(scope, float("-inf")):
                raise GitHubReadError(path, reason="rate_limited")
            if not public and paused_scope is not None and account_paused(paused_scope, now()):
                raise GitHubReadError(path, reason="rate_limited")
            try:
                response = await client.get(path, headers=headers)
            except httpx.TimeoutException as exc:
                raise GitHubReadError(path, reason="timeout") from exc
            except httpx.HTTPError:
                return None
        if public and _rate_limited(response):
            _pause_public(response)
        elif not public and _rate_limited(response):
            until = now() + _rate_limit_pause_s(
                response,
                epoch_now=time.time(),
                fallback_s=_AUTHENTICATED_RATE_LIMIT_PAUSE_S,
            )
            _authenticated_rate_limited_until[scope] = max(
                _authenticated_rate_limited_until.get(scope, until), until
            )
        if not public and paused_scope is not None and response.status_code in (403, 429):
            _pause_account(paused_scope, response, now())
        return response

    async def fetch(path: str) -> Any:
        if token:
            authorized = {**accept, "Authorization": f"Bearer {token}"}
            response = await get(path, authorized, public=False)
            # Not seeing it, unlike a rate limit or error, is worth a read without credentials.
            if response is None or response.status_code not in _RETRY_PUBLIC:
                return _json(response, path)
            if _rate_limited(response) or not public_fallback:
                return _json(response, path)
        elif not public_fallback:
            raise GitHubReadError(path, reason="inaccessible")
        return _json(await get(path, accept, public=True), path)

    return fetch


def _json(response: httpx.Response | None, path: str) -> Any:
    if response is None or response.status_code != 200:
        reason = "provider_error"
        if response is not None:
            if _rate_limited(response):
                reason = "rate_limited"
            elif response.status_code in (401, 403, 404):
                reason = "inaccessible"
        raise GitHubReadError(path, reason=reason)
    try:
        return response.json()
    except ValueError as exc:
        raise GitHubReadError(path) from exc


async def _checks(owner: str, repo: str, sha: str, fetch: Fetch) -> tuple[dict[str, Any], bool]:
    """Bucket the head commit's check runs and commit statuses into failing / pending / total."""
    runs, combined = await asyncio.gather(
        fetch(f"repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100"),
        fetch(f"repos/{owner}/{repo}/commits/{sha}/status?per_page=100"),
        return_exceptions=True,
    )
    failing = pending = total = 0
    partial = False
    read_any = False
    try:
        if isinstance(runs, BaseException):
            raise runs
        listed = runs.get("check_runs") or []
        read_any = True
        partial = int(runs.get("total_count") or 0) > len(listed)
        for run in listed:
            total += 1
            if run.get("status") != "completed":
                pending += 1
            elif run.get("conclusion") not in _PASSING_CONCLUSIONS:
                failing += 1
    except (GitHubReadError, AttributeError, TypeError, ValueError):
        partial = True
    try:
        if isinstance(combined, BaseException):
            raise combined
        statuses = combined.get("statuses") or []
        read_any = True
        status_failing = status_pending = 0
        for status in statuses:
            total += 1
            if status.get("state") == "pending":
                status_pending += 1
            elif status.get("state") in _FAILED_STATES:
                status_failing += 1
        failing += status_failing
        pending += status_pending
        listed_total = int(combined.get("total_count") or 0)
        # A page short of the total, or an overall state its entries don't explain, hides
        # a status: GitHub reports "pending" for none at all, so only returned entries count.
        overall = combined.get("state")
        partial = partial or listed_total > len(statuses)
        if statuses and (
            (overall in _FAILED_STATES and not status_failing)
            or (overall == "pending" and not status_pending)
        ):
            partial = True
    except (GitHubReadError, AttributeError, TypeError, ValueError):
        partial = True
    checks = {"failing": failing, "pending": pending, "total": total, "partial": partial}
    return checks, read_any


def _merge_state(pr: dict[str, Any]) -> str | None:
    # A draft reports ``mergeable_state`` "draft" even with conflicts; ``mergeable`` still says so.
    if pr.get("mergeable") is False:
        return "DIRTY"
    mergeable = pr.get("mergeable_state")
    return mergeable.upper() if isinstance(mergeable, str) else None


async def _read_status(url: str, fetch: Fetch, *, checks: bool = True) -> dict[str, Any] | None:
    match = _PR_URL.match(url)
    if match is None:
        return None
    owner, repo, number = match["owner"], match["repo"], match["number"]
    try:
        pr = await fetch(f"repos/{owner}/{repo}/pulls/{number}")
    except GitHubReadError as exc:
        return {"url": url, "availability": "unavailable", "reason": exc.reason}
    if not isinstance(pr, dict) or pr.get("state") not in ("open", "closed"):
        return {"url": url, "availability": "unavailable", "reason": "provider_error"}
    state = "MERGED" if pr.get("merged_at") else "OPEN" if pr["state"] == "open" else "CLOSED"
    head = pr.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    if checks and state == "OPEN" and isinstance(sha, str) and _SHA.match(sha):
        found, supported = await _checks(owner, repo, sha, fetch)
    else:
        found, supported = dict(_NO_CHECKS), state != "OPEN"
    status = {
        "url": url,
        "state": state,
        "is_draft": pr.get("draft") is True,
        "merge_state_status": _merge_state(pr),
        "checks_supported": supported,
        "checks": found,
    }
    if not checks:
        merged_at = pr.get("merged_at")
        status["merged_at"] = merged_at if isinstance(merged_at, str) else None
        # Public only when GitHub says so; a missing field counts as private.
        base = pr.get("base")
        repo = base.get("repo") if isinstance(base, dict) else None
        status["public"] = isinstance(repo, dict) and repo.get("private") is False
    return status


async def _status(
    url: str, scope: str, fetch: Fetch, now: Callable[[], float], slots: asyncio.Semaphore
) -> dict[str, Any] | None:
    cached = _cache.get((scope, url))
    if cached is not None and cached[0] > now():
        return cached[1]
    lock_key = (asyncio.get_running_loop(), scope, url)
    async with _status_locks.setdefault(lock_key, asyncio.Lock()):
        cached = _cache.get((scope, url))
        if cached is not None and cached[0] > now():
            return cached[1]
        # A few PRs at a time, each through its CI, so the first ones finish before the deadline.
        async with slots:
            status = await _read_status(url, fetch)
        current = now()
        # Drop expired entries so the cache holds only PRs viewed in the last few minutes.
        for key, (expires, _) in _cache.items():
            if expires <= current:
                _cache.pop(key, None)
        if status is not None and (
            status.get("availability") != "unavailable" or status.get("reason") == "inaccessible"
        ):
            ttl = PUBLIC_CACHE_TTL_S if scope == PUBLIC_SCOPE else CACHE_TTL_S
            _cache[(scope, url)] = (current + ttl, status)
        return status


async def pull_request_statuses(
    urls: Sequence[str],
    *,
    scope: str,
    token: str | None = None,
    fetch: Fetch | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: Callable[[], float] = time.monotonic,
    deadline_s: float = STATUS_DEADLINE_S,
    checks: bool = True,
    public_fallback: bool = True,
    pause_account: bool = False,
) -> list[dict[str, Any]]:
    """The live status or unavailability of each GitHub PR at *urls*, in order.

    With *checks* off, each PR costs one read, reports no CI, and bypasses the cache
    so the ticket page never sees a status without its checks.

    Successful and inaccessible statuses are cached under *scope*:
    :data:`CACHE_TTL_S` for an account's reads, :data:`PUBLIC_CACHE_TTL_S` for reads
    without credentials. Concurrent misses share a cache fill; transient failures
    remain uncached. Reads still going at *deadline_s* stop uncached and report that
    they timed out.

    :param urls: Canonical ``https://github.com/<owner>/<repo>/pull/<n>`` URLs; others
        have no status.
    :param scope: Whose reads these are: :data:`PUBLIC_SCOPE`, or the account *token* is.
    :param token: The viewer's GitHub token, from :func:`viewer_credential`.
    :param fetch: Reads one REST path; defaults to the GitHub API as *token*, then
        without credentials.
    :param transport: The GitHub API's HTTP transport (tests); ``None`` uses the network.
    :param deadline_s: Longest the whole batch reads, in seconds.
    :param public_fallback: Whether the default fetch may retry without credentials.
    :param pause_account: Whether a 403 or 429 on *token* pauses *scope*'s reads, on
        the *now* clock; see :func:`account_paused`.
    """
    if not urls:
        return []
    if fetch is None:
        async with httpx.AsyncClient(
            base_url=_API_BASE, timeout=_FETCH_TIMEOUT_S, transport=transport
        ) as client:
            return await pull_request_statuses(
                urls,
                scope=scope,
                fetch=_client_fetch(
                    client,
                    token,
                    scope=scope,
                    public_fallback=public_fallback,
                    paused_scope=scope if pause_account else None,
                    now=now,
                ),
                now=now,
                deadline_s=deadline_s,
                checks=checks,
            )
    statuses: list[dict[str, Any] | None] = [
        {"url": url, "availability": "unavailable", "reason": "timeout"}
        if is_github_pull_request(url)
        else None
        for url in urls
    ]
    slots = asyncio.Semaphore(_CONCURRENT_READS)

    async def read(index: int, url: str) -> None:
        if checks:
            statuses[index] = await _status(url, scope, fetch, now, slots)
            return
        async with slots:
            statuses[index] = await _read_status(url, fetch, checks=False)

    deadline = asyncio.timeout(deadline_s)
    try:
        async with deadline, asyncio.TaskGroup() as reads:
            for index, url in enumerate(urls):
                reads.create_task(read(index, url))
    except TimeoutError:
        if not deadline.expired():
            raise
    return [status for status in statuses if status is not None]


def clear_cache() -> None:
    """Forget cached statuses and any rate-limit pause (tests)."""
    global _public_paused_until
    _cache.clear()
    _status_locks.clear()
    _account_paused_until.clear()
    _authenticated_rate_limited_until.clear()
    _settled.clear()
    _public_paused_until = 0.0
