"""Revalidate the web's kept pull request metadata with conditional REST reads, per pull request.

The web's metadata client keeps each pull request's list fields with the ETag of the
``pulls/<n>`` answer they came from. A ``GetPullRequestListStats`` call it marks with
``revalidate`` sends that ETag back, and the host asks GitHub with ``If-None-Match``:

- a ``304`` answers ``unchanged``, which GitHub doesn't count against the rate limit;
- a ``200`` is the read: the pull request's own fields and its new ETag;
- a host cap reached answers the row ``deferred``, and the web asks again later.

CI comes only from GraphQL's ``statusCheckRollup``, read for every changed head in one query
per account in the same call, within the account's minute's cap. It's read when the head or
the base branch changed, or when the web asks. A read the cap or a rate limit holds back
answers ``deferred``, and one that failed ``failed``: neither ever reads as unchanged, so the
web asks again.

The host keeps no state per pull request; the web owns the validators. Each URL is read as
the account its repository is read as elsewhere, and every row names that login.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from omnigent.runner import github_etag_reads, github_lookup, github_rate_limit
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner.pull_request_errors import PullRequestError
from omnigent.runner.session_prs import PullRequestRef

# The host's caps for these calls, each overridable under ``github.pull_request_metadata`` in
# the host's config. Per (GitHub host, login): GitHub requests at once, REST requests and
# GraphQL queries a minute. Across all accounts: ``gh`` processes at once.
DEFAULT_LIMITS: dict[str, int] = {
    "concurrent_requests": 8,
    "rest_requests_per_minute": 300,
    "graphql_queries_per_minute": 6,
    "gh_processes": 16,
}
_CALL_SECONDS = 20.0
_REQUEST_SECONDS = 5.0
_WINDOW_SECONDS = 60.0
# Every in-flight count across accounts, beside the per-account ones.
_ALL_ACCOUNTS = ("", "")

# Projections that keep the REST answers' shapes, so a row reads the same fields either way.
_PULL_JQ = (
    'if type == "object" then {number, state, merged, draft, title, updated_at, additions,'
    " deletions, changed_files, html_url, user: {login: .user.login},"
    " head: {sha: .head.sha}, base: {sha: .base.sha, ref: .base.ref},"
    " labels: [.labels[:10][]? | {name, color}], label_count: (.labels | length),"
    " requested_reviewers: [.requested_reviewers[:20][]? | {login}],"
    " requested_teams: [.requested_teams[:20][]? | {slug}],"
    " reviewer_count: (.requested_reviewers | length), team_count: (.requested_teams | length)}"
    " else empty end"
)
# Caps on what a pull request's row carries, whatever GitHub sends; the projection applies
# them too, so a long list never crosses the pipe.
MAX_TITLE_CHARACTERS = 512
MAX_REVIEWERS = 20
MAX_LABELS = 10
MAX_LABEL_CHARACTERS = 100
# A user's login, or an app's, which REST names with ``[bot]``.
ACTOR = re.compile(rf"{metadata._LOGIN.pattern}(?:\[bot\])?")
# A team reviewer, as ``org/team``.
TEAM = re.compile(rf"{metadata._LOGIN.pattern}/[A-Za-z0-9][A-Za-z0-9._-]{{0,99}}")
LABEL_COLOR = re.compile(r"[0-9a-fA-F]{6}")


class Deferred(Exception):
    """A host cap, or the call's deadline, left no room for a request."""


class RateLimited(Exception):
    """GitHub said the account is rate limited; nothing more is asked as it in this call."""


def limits() -> dict[str, int]:
    """The caps in force now, read from the host's config on every call."""
    return DEFAULT_LIMITS | {
        key: value
        for key, value in github._config.github_pull_request_metadata_limits().items()
        if key in DEFAULT_LIMITS
    }


_slots = threading.Condition()
# By (GitHub host, login), and _ALL_ACCOUNTS for every account: GitHub requests in flight.
_in_flight: dict[tuple[str, str], int] = {}
# By (GitHub host, login) and kind: when each recent request was sent (monotonic).
_sent: dict[tuple[str, str, str], deque[float]] = {}


@contextmanager
def request_slot(
    account: tuple[str, str],
    kind: str,
    caps: dict[str, int],
    deadline: float,
    *,
    stopped: Callable[[], bool] = lambda: False,
) -> Iterator[None]:
    """Hold a slot for one GitHub request as ``account``, or raise :class:`Deferred`.

    The slot waits for the account's and the host's concurrency caps, at most until
    ``deadline``. A request whose deadline has passed is deferred before it takes capacity or
    counts toward the minute, even when a slot is free. The minute's cap of its ``kind``
    (``rest`` or ``graphql``) is checked under the same lock before and after every wait, and
    the request counts toward it when it gets its slot, so waiters never overshoot it. Nothing
    is kept for an account once its minute has passed. ``stopped`` is checked under the lock
    before and after every wait too: once it says so, as a rate limit does, a waiting request
    is deferred instead of sent.
    """
    per_minute = caps[
        "rest_requests_per_minute" if kind == "rest" else "graphql_queries_per_minute"
    ]
    window_key = (*account, kind)
    with _slots:
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise Deferred
            # Checked again after every wait: requests that got slots meanwhile were counted.
            if stopped():
                raise Deferred
            window = _sent.setdefault(window_key, deque())
            while window and now - window[0] >= _WINDOW_SECONDS:
                window.popleft()
            if len(window) >= per_minute:
                raise Deferred
            if (
                _in_flight.get(account, 0) < caps["concurrent_requests"]
                and _in_flight.get(_ALL_ACCOUNTS, 0) < caps["gh_processes"]
            ):
                break
            if not _slots.wait(deadline - now):
                raise Deferred
        window.append(now)
        for key in (account, _ALL_ACCOUNTS):
            _in_flight[key] = _in_flight.get(key, 0) + 1
    try:
        yield
    finally:
        with _slots:
            for key in (account, _ALL_ACCOUNTS):
                _in_flight[key] -= 1
                if not _in_flight[key]:
                    del _in_flight[key]
            _forget_idle_windows()
            _slots.notify_all()


@contextmanager
def process_slot(caps: dict[str, int], deadline: float) -> Iterator[None]:
    """Hold one of the host's ``gh`` process permits, or raise :class:`Deferred` at ``deadline``.

    For ``gh`` runs that aren't one account's GitHub request, such as looking up an account's
    token and login: they count toward the host-wide cap but no account's budget.
    """
    with _slots:
        while _in_flight.get(_ALL_ACCOUNTS, 0) >= caps["gh_processes"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _slots.wait(remaining):
                raise Deferred
        _in_flight[_ALL_ACCOUNTS] = _in_flight.get(_ALL_ACCOUNTS, 0) + 1
    try:
        yield
    finally:
        with _slots:
            _in_flight[_ALL_ACCOUNTS] -= 1
            if not _in_flight[_ALL_ACCOUNTS]:
                del _in_flight[_ALL_ACCOUNTS]
            _slots.notify_all()


def _forget_idle_windows() -> None:
    now = time.monotonic()
    for key in [
        key for key, sent in _sent.items() if not sent or now - sent[-1] >= _WINDOW_SECONDS
    ]:
        del _sent[key]


@dataclass(frozen=True)
class ReadAccount:
    host: str
    login: str
    kind: metadata.Account
    token: str = field(repr=False)

    @property
    def key(self) -> tuple[str, str]:
        return (self.host.lower(), self.login.lower())


@dataclass
class _Call:
    root: str
    deadline: float
    caps: dict[str, int]
    rate_limit: dict[str, dict[str, int]] = field(default_factory=dict)
    rate_limited: set[tuple[str, str]] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def note_rate_limit(self, headers: dict[str, str]) -> None:
        resource = headers.get("x-ratelimit-resource", "core")
        values = {
            name: int(headers[f"x-ratelimit-{name}"])
            for name in ("remaining", "limit", "reset")
            if headers.get(f"x-ratelimit-{name}", "").isdigit()
        }
        if "remaining" not in values:
            return
        with self.lock:
            known = self.rate_limit.get(resource)
            if known is None or values["remaining"] < known.get(
                "remaining", values["remaining"] + 1
            ):
                self.rate_limit[resource] = values


def _get(
    call: _Call, account: ReadAccount, endpoint: str, etag: str | None, jq: str
) -> github.HttpAnswer | None:
    """One conditional GET as ``account``; ``None`` when gh printed no HTTP answer."""
    condition = ["-H", f"If-None-Match: {etag}"] if etag else []
    argv = ["api", "--hostname", account.host, "--include", *condition, endpoint, "--jq", jq]

    def stopped() -> bool:
        with call.lock:
            return account.key in call.rate_limited

    # The account's stop is checked again once a slot frees, and a rate limit is noted before
    # the slot is released, so a request queued behind one is never sent.
    with request_slot(account.key, "rest", call.caps, call.deadline, stopped=stopped):
        timeout = min(_REQUEST_SECONDS, call.deadline - time.monotonic())
        if timeout <= 0:
            raise Deferred
        result = github._gh(argv, cwd=call.root, token=account.token, timeout=timeout)
        answer = github._http_answer(result)
        if answer is not None:
            call.note_rate_limit(answer.headers)
        # gh names a limit the status and headers may not: a secondary limit's 403 can leave
        # quota and send no Retry-After, and the host's gh wrapper sends no HTTP answer at all.
        if github_rate_limit.classify(*result) is not None or (
            answer is not None
            and (
                answer.code == 429
                or (
                    answer.code == 403
                    and (
                        answer.headers.get("x-ratelimit-remaining") == "0"
                        or "retry-after" in answer.headers
                    )
                )
            )
        ):
            with call.lock:
                call.rate_limited.add(account.key)
            raise RateLimited
    if answer is None:
        return None
    if answer.code == 200 and result[0] != 0:
        return None
    return answer


def _json(answer: github.HttpAnswer) -> Any:
    try:
        return json.loads(answer.body) if answer.body.strip() else None
    except ValueError:
        return None


def _missing(answer: github.HttpAnswer) -> bool:
    """A pull request GitHub says doesn't exist, or that SSO hides from this account."""
    return answer.code == 404 or (answer.code == 403 and "x-github-sso" in answer.headers)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _sha(value: object) -> str | None:
    return (
        value if isinstance(value, str) and github_etag_reads.COMMIT_SHA.fullmatch(value) else None
    )


def _names(items: object, key: str) -> list[str]:
    values = items if isinstance(items, list) else []
    return [
        item[key] for item in values if isinstance(item, dict) and isinstance(item.get(key), str)
    ]


def _logins(items: object, pattern: re.Pattern[str], limit: int) -> list[str]:
    logins = [login for login in _names(items, "login") if pattern.fullmatch(login)]
    return logins[:limit]


def _labels(items: object) -> list[dict[str, str | None]]:
    labels: list[dict[str, str | None]] = []
    for label in items if isinstance(items, list) else []:
        name = _text(label.get("name")) if isinstance(label, dict) else None
        if name is None or not 0 < len(name) <= MAX_LABEL_CHARACTERS:
            continue
        color = _text(label.get("color"))
        labels.append(
            {"name": name, "color": color if color and LABEL_COLOR.fullmatch(color) else None}
        )
    return labels[:MAX_LABELS]


def _teams(reference: PullRequestRef, items: object) -> list[str]:
    """Requested teams as ``org/team``: a team reviewer belongs to the repository's owner."""
    owner = reference.repository.split("/", 1)[0]
    teams = [f"{owner}/{slug}" for slug in _names(items, "slug")]
    return [team for team in teams if TEAM.fullmatch(team)][:MAX_REVIEWERS]


def _length(value: object, items: object) -> int:
    count = _count(value)
    return count if count is not None else len(items) if isinstance(items, list) else 0


def _pull_fields(reference: PullRequestRef, body: dict[str, Any]) -> dict[str, Any]:
    head = body.get("head") if isinstance(body.get("head"), dict) else {}
    base = body.get("base") if isinstance(body.get("base"), dict) else {}
    user = body.get("user") if isinstance(body.get("user"), dict) else {}
    state = _text(body.get("state"))
    reviewers, teams = body.get("requested_reviewers"), body.get("requested_teams")
    login = _text(user.get("login"))
    return {
        "url": github_lookup._answered_url(reference, body.get("html_url")),
        "title": (_text(body.get("title")) or "")[:MAX_TITLE_CHARACTERS],
        "state": "MERGED" if body.get("merged") is True else (state or "").upper() or None,
        "is_draft": body.get("draft") is True,
        "author": login if login is not None and ACTOR.fullmatch(login) else None,
        "additions": _count(body.get("additions")),
        "deletions": _count(body.get("deletions")),
        "changed_files": _count(body.get("changed_files")),
        "updated_at": _text(body.get("updated_at")),
        "head_sha": _sha(head.get("sha")),
        "base_sha": _sha(base.get("sha")),
        "base_ref": _text(base.get("ref")),
        "labels": _labels(body.get("labels")),
        "labels_truncated": _length(body.get("label_count"), body.get("labels")) > MAX_LABELS,
        "requested_reviewers": _logins(reviewers, metadata._LOGIN, MAX_REVIEWERS),
        "requested_teams": _teams(reference, teams),
        "reviewers_truncated": max(
            _length(body.get("reviewer_count"), reviewers), _length(body.get("team_count"), teams)
        )
        > MAX_REVIEWERS,
    }


@dataclass
class _Row:
    reference: PullRequestRef
    account: ReadAccount | None
    validators: Any
    answer: dict[str, Any] = field(default_factory=dict)
    # The head GraphQL reads CI for in this call, if any.
    ci_head: str | None = None


def _ci_reason(validators: Any, fields: dict[str, Any] | None) -> str | None:
    """Why this row's CI is read now, or ``None`` when it isn't."""
    if validators is None:
        return "unknown"
    if fields is not None and fields["head_sha"] != (validators.head_sha or None):
        return "head_changed"
    if fields is not None and validators.base_ref and fields["base_ref"] != validators.base_ref:
        return "base_changed"
    return "asked" if validators.read_ci else None


def _revalidate_row(call: _Call, row: _Row) -> None:
    validators = row.validators
    account = row.account
    assert account is not None
    reference = row.reference
    answer = row.answer
    answer |= {"login": account.login, "account": account.kind}
    read_at = metadata.next_read_at()
    endpoint = f"repos/{reference.repository}/pulls/{reference.number}"
    # A 304 can't name the head, so CI asked for without one is read behind a full pull.
    etag = (
        validators.pull if validators and (validators.head_sha or not validators.read_ci) else ""
    )
    try:
        pull = _get(call, account, endpoint, etag or None, _PULL_JQ)
    except Deferred:
        answer |= {"status": "deferred"}
        return
    if pull is None or pull.code not in (200, 304):
        answer["status"] = "missing" if pull is not None and _missing(pull) else "failed"
        return
    fields: dict[str, Any] | None = None
    if pull.code == 304:
        answer |= {"status": "found", "pull": {"read_at": read_at, "unchanged": True}}
    else:
        body = _json(pull)
        if not isinstance(body, dict):
            answer["status"] = "failed"
            return
        fields = _pull_fields(reference, body)
        answer |= {
            "status": "found",
            "pull": {"read_at": read_at, "etag": pull.etag, "fields": fields},
        }
    head = fields["head_sha"] if fields is not None else (validators.head_sha or None)
    reason = _ci_reason(validators, fields)
    if head is not None and reason is not None:
        row.ci_head = head
        answer["ci"] = {"head_sha": head, "reason": reason}


def _graphql_ci(call: _Call, rows: list[_Row]) -> None:
    """Read CI with GraphQL for the rows that need it: one query per account."""
    by_account: dict[tuple[str, str], list[_Row]] = {}
    for row in rows:
        if row.ci_head is not None and row.account is not None:
            by_account.setdefault(row.account.key, []).append(row)
    for group in by_account.values():
        account = group[0].account
        assert account is not None
        read_at = metadata.next_read_at()
        try:
            if account.key in call.rate_limited:
                raise RateLimited
            with request_slot(account.key, "graphql", call.caps, call.deadline):
                rollups = github_lookup.ci_rollups(
                    call.root, [row.reference for row in group], token=account.token
                )
        except Deferred:
            for row in group:
                row.answer["ci"]["deferred"] = True
            continue
        except (RateLimited, github_lookup.GraphQLRateLimited):
            with call.lock:
                call.rate_limited.add(account.key)
            for row in group:
                row.answer["ci"] |= {"deferred": True, "rate_limited": True}
            continue
        except PullRequestError:
            rollups = {}
        for row in group:
            ci = row.answer["ci"]
            state, head = rollups.get(row.reference.url, (None, None))
            if head != row.ci_head:
                # GitHub's head moved since the pull was read, or the query failed.
                ci["failed"] = True
                continue
            ci |= {"read_at": read_at, "state": state}


def accounts_for(
    root: str, references: list[PullRequestRef], caps: dict[str, int], deadline: float
) -> dict[str, ReadAccount | str]:
    """Each URL's account, or why none can be named; looked up once per account per call.

    Each lookup runs ``gh`` (the token, and ``GET /user`` for the active one) under one of the
    host's process permits. One that can't get a permit by ``deadline`` is ``deferred``.
    """
    resolved: dict[tuple[str, str | None], ReadAccount | str] = {}
    accounts: dict[str, ReadAccount | str] = {}
    with metadata.resolve_deadline():
        for reference in references:
            saved = github._config.github_account_preference(github._repo_argument(reference))
            key = (reference.host.lower(), saved or None)
            if key not in resolved:
                try:
                    with process_slot(caps, deadline):
                        found = metadata.account_for(root, reference)
                except Deferred:
                    found = DEFERRED
                resolved[key] = (
                    found
                    if isinstance(found, str)
                    else ReadAccount(reference.host, found[0], found[1], found[2])
                )
            accounts[reference.url] = resolved[key]
    return accounts


# An account lookup that found no free process permit in time.
DEFERRED = "deferred"


def _validators_by_url(sent: Any) -> dict[str, Any]:
    """The validators sent, by the URL each pull request is read and answered as."""
    by_url: dict[str, Any] = {}
    for url, validators in sent.items():
        try:
            by_url.setdefault(PullRequestRef.from_url(url).url, validators)
        except ValueError:
            continue
    return by_url


def revalidate(root: str, request: Any) -> dict[str, Any]:
    """Revalidate each pull request the request names, with the validators it sent.

    :param request: A ``GetPullRequestListStatsRequest`` with ``revalidate`` set, checked by
        ``workspace_pull_request_input`` before it arrives.
    :returns: A list answer: a row per pull request, with ``status`` (``found``,
        ``missing``, ``failed`` or ``deferred``), its ``login`` and ``account``, its
        ``pull`` and, where it was read, its ``ci``; ``rate_limit`` as GitHub last said it;
        and the host's stamp.
    :raises InvalidPullRequestInput: As the list read does, before any ``gh`` call.
    :raises PullRequestError: For a host the user never set up, before any ``gh`` call.
    """
    references = github_lookup.list_references(list(request.pr_urls))
    stamp = metadata.host_stamp(metadata.next_read_at()) | {"per_row": True}
    validators = _validators_by_url(request.validators)
    rows = [_Row(reference, None, validators.get(reference.url)) for reference in references]
    call = _Call(root, time.monotonic() + _CALL_SECONDS, limits())
    if github._in_sandbox():
        for row in rows:
            row.answer = {"status": "failed", "login_unresolved": "sandbox"}
    else:
        accounts = accounts_for(root, references, call.caps, call.deadline)
        for row in rows:
            account = accounts[row.reference.url]
            if account == DEFERRED:
                row.answer = {"status": "deferred"}
            elif isinstance(account, str):
                row.answer = {"status": "failed", "login_unresolved": account}
            else:
                row.account = account
    pending = [row for row in rows if row.account is not None]
    with github._gh_deadline_scope(call.deadline):
        if pending:
            workers = min(len(pending), call.caps["concurrent_requests"])

            def run(row: _Row) -> None:
                try:
                    _revalidate_row(call, row)
                except RateLimited:
                    row.answer |= {"status": "failed", "rate_limited": True}

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(contextvars.copy_context().run, run, row) for row in pending
                ]
                for future in futures:
                    future.result()
            _graphql_ci(call, pending)
    data = [{"url": row.reference.url, **row.answer} for row in rows]
    return {
        "object": "list",
        "mode": "revalidate",
        "data": data,
        "rate_limit": call.rate_limit,
        "rate_limited": bool(call.rate_limited),
        metadata.STAMP_KEY: stamp,
    }


def reset_for_tests() -> None:
    """Forget every in-flight count and rate window."""
    with _slots:
        _in_flight.clear()
        _sent.clear()
        _slots.notify_all()
