"""Live state and CI of GitHub pull requests, read-only and briefly cached.

Feeds the status pills on a Factory ticket's pull request links and on a project
board's ticket links. Async reads use the viewer's own connected GitHub account when
they have one, then GitHub's public API without credentials, and each account's results
are cached apart, so nobody sees a status read with someone else's credentials.
:func:`pull_request_status` is the synchronous reader the project board uses; it reads
through ``gh api`` and public REST and caches by URL. A PR GitHub won't show (no network,
rate limit, private repo) has no status, and its link stays plain.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx
from cachetools import LRUCache

from omnigent.db.utils import now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import OmnigentError
from omnigent.server import github_pr_intake
from omnigent.server.auth import RESERVED_USER_LOCAL

#: How long an account's read is reused: a glance, not a feed.
CACHE_TTL_S = 60.0
#: Reads without credentials share the server's small hourly allowance, so they last longer.
PUBLIC_CACHE_TTL_S = 300.0
#: Cache scope of reads made without credentials, which every viewer may share.
PUBLIC_SCOPE = "public"
_FETCH_TIMEOUT_S = 6.0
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

_cache: WorkspaceScopedCache[tuple[str, str], tuple[float, dict[str, Any] | None]] = (
    WorkspaceScopedCache(lambda: LRUCache(maxsize=4096))
)
# Until when GitHub has refused the server's reads without credentials, in epoch seconds.
# The allowance is the server's own, whichever workspace spent it.
_public_paused_until = 0.0

#: Reads one GitHub REST path, raising :class:`GitHubReadError` when it can't.
Fetch = Callable[[str], Awaitable[Any]]


class GitHubReadError(Exception):
    """GitHub didn't answer a read."""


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


def _pause_public(response: httpx.Response) -> None:
    global _public_paused_until
    now = time.time()
    try:
        if "retry-after" in response.headers:
            until = now + float(response.headers["retry-after"])
        else:
            until = float(response.headers.get("x-ratelimit-reset", ""))
    except ValueError:
        until = now + PUBLIC_CACHE_TTL_S
    _public_paused_until = max(_public_paused_until, min(until, now + _PAUSE_MAX_S))


def _client_fetch(client: httpx.AsyncClient, token: str | None) -> Fetch:
    """Read paths as *token*'s account, then without credentials when it can't see them."""
    accept = {"Accept": "application/vnd.github+json"}
    reads = asyncio.Semaphore(_CONCURRENT_READS)

    async def get(path: str, headers: dict[str, str], *, public: bool) -> httpx.Response | None:
        async with reads:
            # Checked as each read starts, so reads queued behind a refused one don't go out.
            if public and time.time() < _public_paused_until:
                return None
            try:
                response = await client.get(path, headers=headers)
            except httpx.HTTPError:
                return None
        if public and _rate_limited(response):
            _pause_public(response)
        return response

    async def fetch(path: str) -> Any:
        if token:
            authorized = {**accept, "Authorization": f"Bearer {token}"}
            response = await get(path, authorized, public=False)
            # Not seeing it, unlike a rate limit or error, is worth a read without credentials.
            if response is None or response.status_code not in _RETRY_PUBLIC:
                return _json(response, path)
            if _rate_limited(response):
                return _json(response, path)
        return _json(await get(path, accept, public=True), path)

    return fetch


def _json(response: httpx.Response | None, path: str) -> Any:
    if response is None or response.status_code != 200:
        raise GitHubReadError(path)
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


async def _read_status(url: str, fetch: Fetch) -> dict[str, Any] | None:
    match = _PR_URL.match(url)
    if match is None:
        return None
    owner, repo, number = match["owner"], match["repo"], match["number"]
    try:
        pr = await fetch(f"repos/{owner}/{repo}/pulls/{number}")
    except GitHubReadError:
        return None
    if not isinstance(pr, dict) or pr.get("state") not in ("open", "closed"):
        return None
    state = "MERGED" if pr.get("merged_at") else "OPEN" if pr["state"] == "open" else "CLOSED"
    head = pr.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    if state == "OPEN" and isinstance(sha, str) and _SHA.match(sha):
        checks, supported = await _checks(owner, repo, sha, fetch)
    else:
        checks, supported = dict(_NO_CHECKS), state != "OPEN"
    return {
        "url": url,
        "state": state,
        "is_draft": pr.get("draft") is True,
        "merge_state_status": _merge_state(pr),
        "checks_supported": supported,
        "checks": checks,
    }


async def _status(
    url: str, scope: str, fetch: Fetch, now: Callable[[], float]
) -> dict[str, Any] | None:
    cached = _cache.get((scope, url))
    if cached is not None and cached[0] > now():
        return cached[1]
    status = await _read_status(url, fetch)
    current = now()
    # Drop expired entries so the cache holds only PRs viewed in the last few minutes.
    for key, (expires, _) in _cache.items():
        if expires <= current:
            _cache.pop(key, None)
    # Failures are cached too, so an unreachable GitHub isn't asked again on every view.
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
) -> list[dict[str, Any]]:
    """The live status of each PR at *urls* that GitHub shows, in order; others are left out.

    Each status is cached under *scope*: :data:`CACHE_TTL_S` for an account's reads,
    :data:`PUBLIC_CACHE_TTL_S` for reads without credentials.

    :param urls: Canonical ``https://github.com/<owner>/<repo>/pull/<n>`` URLs; others
        have no status.
    :param scope: Whose reads these are: :data:`PUBLIC_SCOPE`, or the account *token* is.
    :param token: The viewer's GitHub token, from :func:`viewer_credential`.
    :param fetch: Reads one REST path; defaults to the GitHub API as *token*, then
        without credentials.
    :param transport: The GitHub API's HTTP transport (tests); ``None`` uses the network.
    """
    if not urls:
        return []
    if fetch is not None:
        statuses = await asyncio.gather(*(_status(url, scope, fetch, now) for url in urls))
        return [status for status in statuses if status is not None]
    async with httpx.AsyncClient(
        base_url=_API_BASE, timeout=_FETCH_TIMEOUT_S, transport=transport
    ) as client:
        return await pull_request_statuses(
            urls, scope=scope, fetch=_client_fetch(client, token), now=now
        )


# The synchronous reader's cache, keyed by URL alone, and the lock its threads share.
_sync_cache: WorkspaceScopedCache[str, tuple[float, dict[str, Any] | None]] = (
    WorkspaceScopedCache()
)
_sync_lock = threading.Lock()
_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "action_required"})

#: Reads one GitHub REST path synchronously, raising when it can't.
SyncFetch = Callable[[str], Any]


def _default_fetch(path: str) -> Any:
    return github_pr_intake.fetch_json(path, timeout_s=_FETCH_TIMEOUT_S)


def _checks_sync(owner: str, repo: str, sha: str, fetch: SyncFetch) -> tuple[dict[str, Any], bool]:
    """Bucket the head commit's check runs and commit statuses into failing / pending / total."""
    failing = pending = total = 0
    partial = False
    read_any = False
    try:
        runs = fetch(f"repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100")
        read_any = True
        listed = runs.get("check_runs") or []
        partial = int(runs.get("total_count") or 0) > len(listed)
        for run in listed:
            total += 1
            if run.get("status") != "completed":
                pending += 1
            elif run.get("conclusion") in _FAILED_CONCLUSIONS:
                failing += 1
    except (OmnigentError, AttributeError, TypeError, ValueError):
        partial = True
    try:
        combined = fetch(f"repos/{owner}/{repo}/commits/{sha}/status")
        read_any = True
        for status in combined.get("statuses") or []:
            total += 1
            if status.get("state") == "pending":
                pending += 1
            elif status.get("state") in _FAILED_STATES:
                failing += 1
    except (OmnigentError, AttributeError, TypeError, ValueError):
        partial = True
    checks = {"failing": failing, "pending": pending, "total": total, "partial": partial}
    return checks, read_any


def _read_status_sync(url: str, fetch: SyncFetch) -> dict[str, Any] | None:
    try:
        owner, repo, number = github_pr_intake.parse_pr_url(url)
        pr = fetch(f"repos/{owner}/{repo}/pulls/{number}")
    except OmnigentError:
        return None
    if not isinstance(pr, dict) or pr.get("state") not in ("open", "closed"):
        return None
    state = "MERGED" if pr.get("merged_at") else "OPEN" if pr["state"] == "open" else "CLOSED"
    sha = (pr.get("head") or {}).get("sha")
    checks, supported = (
        _checks_sync(owner, repo, sha, fetch)
        if state == "OPEN" and isinstance(sha, str)
        else (dict(_NO_CHECKS), True)
    )
    mergeable = pr.get("mergeable_state")
    return {
        "url": url,
        "state": state,
        "is_draft": bool(pr.get("draft")),
        "merge_state_status": mergeable.upper() if isinstance(mergeable, str) else None,
        "checks_supported": supported,
        "checks": checks,
        "additions": pr.get("additions") if isinstance(pr.get("additions"), int) else None,
        "deletions": pr.get("deletions") if isinstance(pr.get("deletions"), int) else None,
    }


def pull_request_status(
    url: str, *, fetch: SyncFetch | None = None, now: Callable[[], float] = time.monotonic
) -> dict[str, Any] | None:
    """One PR's live status for the project board, or None when GitHub can't show it.

    Synchronous, so call it from a worker thread. Cached for ``CACHE_TTL_S``.

    :param url: A ``https://github.com/<owner>/<repo>/pull/<n>`` URL.
    :param fetch: Reads one GitHub REST path; defaults to ``gh api``, then public REST.
    """
    with _sync_lock:
        cached = _sync_cache.get(url)
        if cached is not None and cached[0] > now():
            return cached[1]
    status = _read_status_sync(url, fetch or _default_fetch)
    with _sync_lock:
        current = now()
        # Drop expired entries so the cache only holds PRs viewed in the last minute.
        for stale in [key for key, (expires, _) in _sync_cache.items() if expires <= current]:
            del _sync_cache[stale]
        # Failures are cached too, so an unreachable GitHub isn't retried on every view.
        _sync_cache[url] = (current + CACHE_TTL_S, status)
    return status


def clear_cache() -> None:
    """Forget cached statuses and any rate-limit pause (tests)."""
    global _public_paused_until
    _cache.clear()
    _public_paused_until = 0.0
    with _sync_lock:
        _sync_cache.clear()
