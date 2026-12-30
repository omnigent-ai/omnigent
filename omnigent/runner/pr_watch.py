"""Runner-side pull request watches for ``sys_watch_pull_request``.

A watch is a session timer task, like ``sys_watch_set``. Each look reads the PR the way
the panel does and compares it with what the session was last told; a wake carries
generated text only. Forge text reaches the agent only through the untrusted inbox and
the untrusted tool result.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner import pr_resource
from omnigent.runner import watch as _watch
from omnigent.runner.github_resource import PR_READ_ANSWERED
from omnigent.runner.journal_tools import read_server_info_response
from omnigent.runner.session_prs import PullRequestRef
from omnigent.tools.builtins.watch import validate_pr_watch_args

_logger = logging.getLogger(__name__)
TOOL_NAME = "sys_watch_pull_request"
MAX_PR_WATCH_WAKES = 20
PR_WATCH_LOOK_SECONDS = 60.0
PR_WATCH_MAX_INTERVAL_SECONDS = 900.0
PR_WATCH_MAX_FAILED_READS = 5
PR_WATCH_HOLD_SECONDS = 600.0
PR_WATCH_MAX_THREAD_PAGES = 8
_LIST_ITEMS, _LIST_CHARS = 10, 500
_FINAL_STATES = frozenset({"MERGED", "CLOSED"})
_REVIEW_KINDS = {"CHANGES_REQUESTED": "changes_requested", "APPROVED": "approved"}
# (author, link, created_at): a review body shares its PR's link, so its time tells it apart.
Comment = tuple[str, str, str]


@dataclass(frozen=True)
class PullRequestSnapshot:
    """The parts of one PR read that decide what the session is told."""

    state: str | None
    head_sha: str | None
    merge_state_status: str | None
    review_decision: str | None
    pending_checks: int
    failing_checks: frozenset[tuple[str, str]]  # (check name, link)
    comments: frozenset[Comment]  # conversation and review bodies, not the account's own
    inline_comments: frozenset[Comment] | None  # None: conversations unknown on this look


@dataclass(frozen=True)
class PullRequestEvent:
    """One kind of news, how many items it has, and their (label, link) pairs."""

    kind: str
    count: int
    items: tuple[tuple[str, str], ...] = ()


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _answered(info: Mapping[str, Any]) -> bool:
    return info.get("pr_read") == PR_READ_ANSWERED and bool(_dict(info.get("pr")))


def _rate_limited(info: Mapping[str, Any]) -> bool:
    return "rate_limited" in info or info.get("pr_read_reason") == "rate_limited"


def _authored(entries: Iterable[Any], own_login: str | None) -> frozenset[Comment]:
    """Entries the account the runner reads with did not write."""
    kept: set[Comment] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            continue
        if "viewer_did_author" in entry:
            own = entry["viewer_did_author"] is True
        else:
            own = own_login is not None and entry.get("author") == own_login
        if not own:
            kept.add(
                (str(entry.get("author") or ""), entry["url"], str(entry.get("created_at") or ""))
            )
    return frozenset(kept)


def snapshot_from_read(
    info: Mapping[str, Any], threads: Mapping[str, Any] | None
) -> PullRequestSnapshot:
    """Snapshot a read; ``threads`` is ``None`` when the conversations are unknown."""
    pr = _dict(info.get("pr"))
    checks = _dict(pr.get("checks"))
    login = info.get("selected_account")
    own_login = login if isinstance(login, str) else None
    inline = None
    if threads is not None:
        inline = _authored(
            [
                comment
                for thread in _dict(threads).get("data") or []
                for comment in _dict(_dict(thread).get("comments")).get("data") or []
            ],
            own_login,
        )
    return PullRequestSnapshot(
        state=pr.get("state"),
        head_sha=pr.get("head_sha"),
        merge_state_status=pr.get("merge_state_status"),
        review_decision=pr.get("review_decision"),
        pending_checks=int(checks.get("pending") or 0),
        failing_checks=frozenset(
            (str(run.get("name") or "check"), str(run.get("url") or ""))
            for run in checks.get("runs") or []
            if isinstance(run, dict) and run.get("bucket") == "failing"
        ),
        comments=_authored(pr.get("comments") or [], own_login),
        inline_comments=inline,
    )


def changes(
    told: PullRequestSnapshot, current: PullRequestSnapshot
) -> tuple[PullRequestEvent, ...]:
    """The news in ``current`` since the session was last told (``told``)."""
    same_head = current.head_sha == told.head_sha
    events: list[PullRequestEvent] = []
    fresh = tuple(
        sorted(
            item
            for item in current.failing_checks
            if not (same_head and item in told.failing_checks)
        )
    )
    if fresh:
        events.append(PullRequestEvent("checks_failed", len(fresh), fresh))
    if current.merge_state_status == "DIRTY" and told.merge_state_status != "DIRTY":
        events.append(PullRequestEvent("conflict", 1))
    review = _REVIEW_KINDS.get(current.review_decision or "")
    if review and current.review_decision != told.review_decision:
        events.append(PullRequestEvent(review, 1))
    known = {
        (link, created)
        for _, link, created in told.comments | (told.inline_comments or frozenset())
    }
    seen = current.comments | (current.inline_comments or frozenset())
    new = tuple(sorted(item for item in seen if (item[1], item[2]) not in known))
    if new:
        events.append(PullRequestEvent("comments", len(new), tuple((a, u) for a, u, _ in new)))
    if current.state in _FINAL_STATES and told.state not in _FINAL_STATES:
        events.append(PullRequestEvent("merged" if current.state == "MERGED" else "closed", 1))
    return tuple(events)


def advance(
    told: PullRequestSnapshot, current: PullRequestSnapshot, *, woke: bool
) -> PullRequestSnapshot:
    """What the session knows after a look: a wake told it everything; otherwise only
    news that cleared is dropped, so it can be news again."""
    merge, review = current.merge_state_status, current.review_decision
    if merge in (None, "UNKNOWN") or (merge == "DIRTY" and not woke):
        merge = told.merge_state_status
    if woke:
        inline = told.inline_comments
        if current.inline_comments is not None:
            inline = (inline or frozenset()) | current.inline_comments
        return replace(
            current,
            merge_state_status=merge,
            comments=told.comments | current.comments,
            inline_comments=inline,
        )
    if review in _REVIEW_KINDS:
        review = told.review_decision
    still = current.failing_checks if current.head_sha == told.head_sha else frozenset()
    return replace(
        told,
        failing_checks=told.failing_checks & still,
        merge_state_status=merge,
        review_decision=review,
    )


def _listing(items: tuple[tuple[str, str], ...], keys: tuple[str, str]) -> dict[str, Any]:
    """Bounded untrusted list: the first items with their fields, and how many are left."""
    return {
        "items": [
            dict(zip(keys, (value[:_LIST_CHARS] for value in item), strict=True))
            for item in items[:_LIST_ITEMS]
        ],
        "more": max(len(items) - _LIST_ITEMS, 0),
    }


def _details(events: Iterable[PullRequestEvent]) -> dict[str, Any]:
    return {
        event.kind: _listing(
            event.items, ("name", "url") if event.kind == "checks_failed" else ("author", "url")
        )
        for event in events
        if event.items
    }


async def _flag_live(server_client: httpx.AsyncClient) -> bool | None:
    """Whether the server's ``pull_request_watch`` flag is on now; ``None`` if unreadable."""
    try:
        response = await read_server_info_response(server_client)
        info = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if info is None:
        return None
    return _dict(_dict(info).get("features")).get("pull_request_watch") is True


def _read(
    root: str, conversation_id: str, pr_url: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Read the PR as the panel does, with every conversation page; ``None`` if partial."""
    info = pr_resource.pr_info(root, session_id=conversation_id, pr_url=pr_url)
    if not _answered(info):
        return info, None
    threads: list[Any] = []
    after, head, base, pages = "", "", "", 0
    try:
        while True:
            page = pr_resource.pr_review_threads(
                root,
                session_id=conversation_id,
                pr_url=pr_url,
                after=after,
                head_sha=head,
                base_sha=base,
                account_rights=True,
            )
            if page.get("warning"):
                return info, None
            threads.extend(page.get("data") or [])
            pages += 1
            if (
                not page.get("has_more")
                or not page.get("next_cursor")
                or pages >= PR_WATCH_MAX_THREAD_PAGES
            ):
                return info, {"data": threads}
            after = page["next_cursor"]
            head, base = page.get("head_sha") or "", page.get("base_sha") or ""
    except Exception:  # conversations are unknown on this look; the PR read stands
        _logger.debug("PR watch could not read review conversations", exc_info=True)
        return info, None


async def _pr_watch_loop(
    *,
    watch_id: str,
    conversation_id: str,
    root: str,
    server_client: httpx.AsyncClient,
    session_inbox: asyncio.Queue[dict[str, Any]],
    baseline: PullRequestSnapshot,
    pr_url: str,
    ttl_seconds: float,
) -> None:
    """Look at the PR on a schedule; wake the session once per batch of news."""
    told = baseline
    deadline = _watch._monotonic() + ttl_seconds
    interval, wakes, failures, held_since = PR_WATCH_LOOK_SECONDS, 0, 0, None
    try:
        while True:
            await _watch._sleep(min(interval, max(deadline - _watch._monotonic(), 0.0)))
            if _watch._monotonic() >= deadline:
                return
            live = await _flag_live(server_client)
            if live is False:
                return
            if live is None:  # the server could not say; try again on the next look
                continue
            try:
                info, threads = await asyncio.to_thread(_read, root, conversation_id, pr_url)
            except Exception:
                _logger.warning("PR watch %s read failed", watch_id, exc_info=True)
                info, threads = {}, None
            if not _answered(info):
                if not _rate_limited(info):  # a rate limit waits and does not count
                    failures += 1
                    if failures >= PR_WATCH_MAX_FAILED_READS:
                        await _watch._post_watch_wake(
                            server_client=server_client,
                            conversation_id=conversation_id,
                            watch_id=watch_id,
                            event="failed",
                            note=None,
                            metadata_lines=[
                                f"consecutive_failed_reads={failures}",
                                f"pull request: {pr_url}",
                                "watch ended",
                            ],
                        )
                        return
                interval = min(interval * 2, PR_WATCH_MAX_INTERVAL_SECONDS)
                continue
            failures = 0
            current = snapshot_from_read(info, threads)
            if told.inline_comments is None:  # the first good read is their baseline, not news
                told = replace(told, inline_comments=current.inline_comments)
            events = changes(told, current)
            ended = current.state in _FINAL_STATES
            busy = bool(events) or current.pending_checks > 0
            interval = (
                PR_WATCH_LOOK_SECONDS if busy else min(interval * 2, PR_WATCH_MAX_INTERVAL_SECONDS)
            )
            if not events:
                held_since = None
                told = advance(told, current, woke=False)
                if ended:
                    return
                continue
            if held_since is None:
                held_since = _watch._monotonic()
            if (
                not ended
                and current.pending_checks > 0
                and _watch._monotonic() - held_since < PR_WATCH_HOLD_SECONDS
            ):
                told = advance(told, current, woke=False)
                continue
            last = ended or wakes + 1 >= MAX_PR_WATCH_WAKES
            details = _details(events)
            in_inbox = bool(details) and _watch._deliver_untrusted_output_to_inbox(
                session_inbox,
                conversation_id=conversation_id,
                watch_id=watch_id,
                event="triggered",
                exit_code=None,
                untrusted_stdout=json.dumps(details, ensure_ascii=False),
                tool_name=TOOL_NAME,
            )
            lines = [
                "events: "
                + ", ".join(e.kind if e.count == 1 else f"{e.kind}={e.count}" for e in events),
                f"pull request: {pr_url}",
                f"wake {wakes + 1} of {MAX_PR_WATCH_WAKES}",
            ]
            if last:
                lines.append("watch ended")
            if in_inbox:
                lines.append("Call sys_read_inbox for details.")
            accepted = await _watch._post_watch_wake(
                server_client=server_client,
                conversation_id=conversation_id,
                watch_id=watch_id,
                event="triggered",
                note=None,
                metadata_lines=lines,
            )
            if not accepted:  # nothing is lost: told stays as it was, so the next look retries
                continue
            wakes += 1
            told = advance(told, current, woke=True)
            held_since = None
            if last:
                return
    finally:
        current = asyncio.current_task()
        if current is not None:
            _watch._unregister_if_owned(conversation_id, watch_id, current)


def _watch_id(conversation_id: str, pr_url: str) -> str:
    digest = hashlib.sha256(f"{conversation_id}\0{pr_url}".encode()).hexdigest()[:32]
    return f"{_watch._WATCH_ID_PREFIX}pr_{digest}"


def _error(message: str) -> str:
    return json.dumps({"error": message})


async def execute_pr_watch_set(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    runner_workspace: str | Path | None = None,
    agent_spec: object = None,
    session_inbox: asyncio.Queue[dict[str, Any]] | None = None,
    session_inboxes: Mapping[str, asyncio.Queue[dict[str, Any]]] | None = None,
) -> str:
    """Watch a session-linked GitHub PR. A repeat call on the same PR replaces its watch."""
    from omnigent.runner import app as _app
    from omnigent.runner.watch import MAX_WATCHERS_PER_SESSION, _resolve_watch_cwd

    validated = validate_pr_watch_args(args)
    if isinstance(validated, str):
        return _error(validated)
    if server_client is None or conversation_id is None or session_inbox is None:
        return _error(f"{TOOL_NAME} requires a server client and an active session inbox")

    def inbox_current() -> bool:
        return session_inboxes is None or session_inboxes.get(conversation_id) is session_inbox

    if not inbox_current():
        return _error("session was deleted or replaced before the watch was set")
    if await _flag_live(server_client) is not True:
        return _error(
            "pull request watches are not enabled by the server, or it could not say; try again"
        )
    root = _resolve_watch_cwd(runner_workspace, agent_spec)
    if root is None:
        return _error(f"{TOOL_NAME} requires a workspace")
    try:
        url = PullRequestRef.from_url(validated.url).url
    except ValueError:
        return _error("url must be a pull request URL")
    try:
        pr_resource._selected_pr(conversation_id, url)
    except ValueError:
        return _error(
            "pull request is not linked to this session; link it with sys_session_link_pr first"
        )
    try:
        info, threads = await asyncio.to_thread(_read, str(root), conversation_id, url)
    except Exception:
        _logger.warning("PR watch baseline read failed", exc_info=True)
        return _error("could not read the pull request now; try again")
    if not _answered(info):
        return _error(
            f"could not read the pull request now ({info.get('pr_read_reason', 'unknown')})"
        )
    if not isinstance(info.get("selected_account"), str):
        return _error(
            "the watch needs to know which account it reads as, so it can ignore your own "
            "comments; only GitHub reports that today"
        )
    baseline = snapshot_from_read(info, threads)
    if baseline.state in _FINAL_STATES:
        return _error("nothing to watch: the pull request is already merged or closed")
    if not inbox_current():  # the session may have closed during the read
        return _error("session was deleted or replaced before the watch was set")
    watch_id = _watch_id(conversation_id, url)
    timers = _app._session_timers.get(conversation_id) or {}
    previous = timers.get(watch_id)
    replaces = previous is not None
    if _watch.active_watch_count(conversation_id) - int(replaces) >= MAX_WATCHERS_PER_SESSION:
        return _error(
            f"session already has {MAX_WATCHERS_PER_SESSION} active watchers; "
            "cancel one with sys_watch_cancel first"
        )
    task = asyncio.create_task(
        _pr_watch_loop(
            watch_id=watch_id,
            conversation_id=conversation_id,
            root=str(root),
            server_client=server_client,
            session_inbox=session_inbox,
            baseline=baseline,
            pr_url=url,
            ttl_seconds=validated.ttl_seconds,
        ),
        name=f"pr-watch-{watch_id}",
    )
    if previous is not None:
        previous.cancel()
    _app.register_timer(conversation_id, watch_id, task)
    expires = datetime.now(UTC) + timedelta(seconds=validated.ttl_seconds)
    return json.dumps(
        {
            "watch_id": watch_id,
            "pr_url": url,
            "expires_at": expires.isoformat(),
            "state": baseline.state,
            "merge_state_status": baseline.merge_state_status,
            "review_decision": baseline.review_decision,
            "pending_checks": baseline.pending_checks,
            "untrusted_failing_checks": (
                _listing(tuple(sorted(baseline.failing_checks)), ("name", "url"))
                if baseline.failing_checks
                else None
            ),
        }
    )
