"""Revalidate the web's kept pull request metadata with conditional REST reads, per pull request.

The web's metadata client keeps each pull request's list fields with the ETags of the REST
answers they came from, in three groups: ``pull`` (``pulls/<n>``), ``reviews``
(``pulls/<n>/reviews``) and ``checks`` (the head's check runs and combined status). A
``GetPullRequestListStats`` call it marks with ``revalidate`` sends those ETags back, and the
host asks GitHub with ``If-None-Match``:

- a ``304`` answers ``unchanged``, which GitHub doesn't count against the rate limit;
- a ``200`` is the read: the group's fields and its new ETags;
- a host cap reached answers the group ``deferred``, and the web asks again later.

The host keeps no state per pull request; the web owns the validators. Each URL is read as
the account its repository is read as elsewhere, and every row names that login.

CI comes from one source per head, named in ``ci.source``. REST decides, rolled up as GraphQL's
``statusCheckRollup`` would, unless the required checks can't be read from both the branch
protection rule (the web's ``required_checks``) and the branch's rulesets, the head has more
check runs than are read, or the web saw the two disagree on the repository. Then GraphQL
decides: the REST answers only notice a change, and a changed head's rollup is read again
with one GraphQL query per account in the same call.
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
from urllib.parse import quote

from omnigent.runner import github_etag_reads, github_lookup, pull_request_ci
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
_CHECK_RUNS_PER_PAGE = 100
_STATUSES_PER_PAGE = 100
_REVIEWS_PER_PAGE = 100
_RULES_PER_PAGE = 100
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
_ACTOR = re.compile(rf"{metadata._LOGIN.pattern}(?:\[bot\])?")
# A team reviewer, as ``org/team``.
TEAM = re.compile(rf"{metadata._LOGIN.pattern}/[A-Za-z0-9][A-Za-z0-9._-]{{0,99}}")
_LABEL_COLOR = re.compile(r"[0-9a-fA-F]{6}")
_REVIEWS_JQ = (
    'if type == "array" then [.[] | {id, state, submitted_at, user: {login: .user.login}}]'
    " else empty end"
)
_CHECK_RUNS_JQ = (
    'if type == "object" then {total_count, check_runs: [.check_runs[]? |'
    " {id, name, status, conclusion, started_at, app: {id: .app.id}}]} else empty end"
)
_STATUS_JQ = (
    'if type == "object" then {state, total_count, statuses: [.statuses[]? |'
    " {id, context, state, created_at, updated_at}]} else empty end"
)
_RULES_JQ = (
    'if type == "array" then [.[] | {type, parameters: {required_status_checks:'
    " [.parameters.required_status_checks[]? | {context}]}}] else empty end"
)
# A review that sets a reviewer's state; a comment counts only when none has.
_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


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
    ``deadline``. The minute's cap of its ``kind`` (``rest`` or ``graphql``) is checked under
    the same lock before and after every wait, and the request counts toward it when it gets
    its slot, so waiters never overshoot it. Nothing is kept for an account once its minute
    has passed. ``stopped`` is checked under the lock before and after every wait too: once it
    says so, as a rate limit does, a waiting request is deferred instead of sent.
    """
    per_minute = caps[
        "rest_requests_per_minute" if kind == "rest" else "graphql_queries_per_minute"
    ]
    window_key = (*account, kind)
    with _slots:
        while True:
            # Checked again after every wait: requests that got slots meanwhile were counted.
            if stopped():
                raise Deferred
            now = time.monotonic()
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
            remaining = deadline - now
            if remaining <= 0 or not _slots.wait(remaining):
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
class _Account:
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
    # By (account, repository, branch): the rulesets' required checks, or None if unreadable.
    rules: dict[tuple[tuple[str, str], str, str], list[str] | None] = field(default_factory=dict)
    rule_reads: dict[tuple[tuple[str, str], str, str], threading.Lock] = field(
        default_factory=dict
    )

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
    call: _Call, account: _Account, endpoint: str, etag: str | None, jq: str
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
        if answer is None:
            return None
        call.note_rate_limit(answer.headers)
        if answer.code == 429 or (
            answer.code == 403
            and (
                answer.headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in answer.headers
            )
        ):
            with call.lock:
                call.rate_limited.add(account.key)
            raise RateLimited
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
            {"name": name, "color": color if color and _LABEL_COLOR.fullmatch(color) else None}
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
        "author": login if login is not None and _ACTOR.fullmatch(login) else None,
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


def latest_reviews(reviews: list[Any]) -> list[dict[str, str]]:
    """Each reviewer's latest state, as GraphQL's ``latestReviews`` gives it.

    A review that approves, requests changes or was dismissed sets the state; a comment sets
    it only for a reviewer with no such review. Pending reviews are the author's own drafts.
    """
    latest: dict[str, str] = {}
    for review in reviews:
        if not isinstance(review, dict):
            continue
        user = review.get("user")
        login = _text(user.get("login")) if isinstance(user, dict) else None
        state = _text(review.get("state"))
        if login is None or state is None or state == "PENDING":
            continue
        if state in _REVIEW_STATES or latest.get(login, "COMMENTED") == "COMMENTED":
            latest[login] = state
    return [{"login": login, "state": state} for login, state in latest.items()]


def _parallel(tasks: list[Callable[[], Any]]) -> list[Any]:
    """Run ``tasks`` side by side, each in this context (deadline, account), in order."""
    if len(tasks) == 1:
        return [tasks[0]()]
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(contextvars.copy_context().run, task) for task in tasks]
        return [future.result() for future in futures]


@dataclass
class _ChecksRead:
    """One head's check answers, read in full within this call."""

    etags: list[str | None]
    status_etag: str | None
    check_runs: list[Any]
    statuses: list[Any]
    too_many: bool


def _pages_needed(body: Any) -> int | None:
    total = _count(body.get("total_count")) if isinstance(body, dict) else None
    return None if total is None else max(1, -(-total // _CHECK_RUNS_PER_PAGE))


def _read_checks(
    call: _Call,
    account: _Account,
    reference: PullRequestRef,
    head: str,
    etags: list[str],
    status_etag: str | None,
) -> _ChecksRead | None:
    """Read the head's check runs and status, with ``etags`` where they're for this head.

    :returns: ``None`` when every answer was a ``304`` for an ETag sent; else every page read
        in full, re-reading a page that answered ``304`` without its ETag.
    :raises PullRequestError: When an answer failed.
    """
    commit = f"repos/{reference.repository}/commits/{head}"

    def page(number: int) -> str:
        return f"{commit}/check-runs?per_page={_CHECK_RUNS_PER_PAGE}&page={number}"

    status = f"{commit}/status?per_page={_STATUSES_PER_PAGE}"
    pages = max(1, len(etags))
    requests = [
        (page(number), etags[number - 1] if number <= len(etags) else None, _CHECK_RUNS_JQ)
        for number in range(1, pages + 1)
    ]
    requests.append((status, status_etag, _STATUS_JQ))
    answers = _parallel(
        [lambda request=request: _get(call, account, *request) for request in requests]
    )
    if any(answer is None or answer.code not in (200, 304) for answer in answers):
        raise PullRequestError("failed")
    if all(answer.code == 304 for answer in answers) and len(etags) == pages and status_etag:
        return None
    # A group that changed is read in full, within this call: re-read what answered 304.
    reread = [index for index, answer in enumerate(answers) if answer.code == 304]
    again = (
        _parallel(
            [
                lambda request=requests[index]: _get(call, account, request[0], None, request[2])
                for index in reread
            ]
        )
        if reread
        else []
    )
    for index, answer in zip(reread, again, strict=True):
        if answer is None or answer.code != 200:
            raise PullRequestError("failed")
        answers[index] = answer
    page_answers, status_answer = answers[:-1], answers[-1]
    needed = _pages_needed(_json(page_answers[0]))
    if needed is None:
        raise PullRequestError("failed")
    too_many = needed > github_etag_reads.MAX_CHECK_RUN_PAGES
    if not too_many and needed > pages:
        more = _parallel(
            [
                lambda number=number: _get(call, account, page(number), None, _CHECK_RUNS_JQ)
                for number in range(pages + 1, needed + 1)
            ]
        )
        if any(answer is None or answer.code != 200 for answer in more):
            raise PullRequestError("failed")
        page_answers += more
    page_answers = page_answers[: max(1, needed)] if not too_many else page_answers
    check_runs: list[Any] = []
    for answer in page_answers:
        body = _json(answer)
        runs = body.get("check_runs") if isinstance(body, dict) else None
        if not isinstance(runs, list):
            raise PullRequestError("failed")
        check_runs += runs
    status_body = _json(status_answer)
    statuses = status_body.get("statuses") if isinstance(status_body, dict) else None
    if not isinstance(statuses, list):
        raise PullRequestError("failed")
    status_total = _count(status_body.get("total_count")) or len(statuses)
    overflowed = too_many or status_total > _STATUSES_PER_PAGE
    # The pages read don't cover an overflowed set, so their ETags can't confirm it unchanged:
    # none are published, and every probe reads it again and lets GraphQL decide.
    return _ChecksRead(
        etags=[] if overflowed else [answer.etag for answer in page_answers],
        status_etag=None if overflowed else status_answer.etag,
        check_runs=check_runs,
        statuses=statuses,
        too_many=overflowed,
    )


def _ruleset_checks(
    call: _Call, account: _Account, reference: PullRequestRef, branch: str
) -> list[str] | None:
    """The checks the branch's rulesets require, read once per call; ``None`` if unreadable."""
    key = (account.key, reference.repository.lower(), branch)
    with call.lock:
        reading = call.rule_reads.setdefault(key, threading.Lock())
    # Rows of one repository and branch wait for the first one's read.
    with reading:
        with call.lock:
            if key in call.rules:
                return call.rules[key]
        endpoint = (
            f"repos/{reference.repository}/rules/branches/{quote(branch, safe='')}"
            f"?per_page={_RULES_PER_PAGE}"
        )
        answer = _get(call, account, endpoint, None, _RULES_JQ)
        body = _json(answer) if answer is not None and answer.code == 200 else None
        # A full page may have more rules after it, which no one read.
        full = isinstance(body, list) and len(body) >= _RULES_PER_PAGE
        checks = None if full else pull_request_ci.ruleset_required_checks(body)
        with call.lock:
            call.rules[key] = checks
        return checks


@dataclass
class _Row:
    reference: PullRequestRef
    account: _Account | None
    validators: Any
    answer: dict[str, Any] = field(default_factory=dict)
    # Set when GraphQL decides CI and the head changed: the head to read it for.
    graphql_head: str | None = None
    rest_state: str | None = None


def _base_changed(validators: Any, base_ref: str | None) -> bool:
    """Whether the pull request now targets another branch than its required checks are for."""
    return (
        validators is not None
        and bool(validators.base_ref)
        and base_ref is not None
        and base_ref != validators.base_ref
    )


def _checks_group(
    call: _Call, row: _Row, head: str, moved: bool, base_ref: str | None
) -> dict[str, Any]:
    validators = row.validators
    account = row.account
    assert account is not None
    # A retarget is read in full like a moved head: its checks' 304s can't say which branch's
    # required checks decide, so they never answer it unchanged.
    same_head = (
        not moved
        and not _base_changed(validators, base_ref)
        and validators is not None
        and validators.head_sha == head
    )
    etags = list(validators.check_runs) if same_head else []
    status_etag = (validators.status or None) if same_head else None
    read_at = metadata.next_read_at()
    checks = _read_checks(call, account, row.reference, head, etags, status_etag)
    if checks is None:
        return {"read_at": read_at, "head_sha": head, "unchanged": True}
    source, reason = "rest", None
    required: list[str] = list(validators.required_checks) if validators is not None else []
    if validators is not None and validators.ci_graphql_only:
        source, reason = "graphql", "graphql_only"
    elif checks.too_many:
        source, reason = "graphql", "too_many_checks"
    elif validators is None or not validators.required_checks_known:
        source, reason = "graphql", "required_checks_unknown"
    elif base_ref is None or not validators.base_ref:
        source, reason = "graphql", "base_unknown"
    elif base_ref != validators.base_ref:
        # The rule's required checks are the old base branch's: GraphQL decides until the
        # web learns the new branch's.
        source, reason = "graphql", "base_changed"
    else:
        rulesets = _ruleset_checks(call, account, row.reference, base_ref)
        if rulesets is None:
            source, reason = "graphql", "rulesets_unreadable"
        else:
            required += [name for name in rulesets if name not in required]
    group: dict[str, Any] = {
        "read_at": read_at,
        "head_sha": head,
        "etags": {"check_runs": checks.etags, "status": checks.status_etag},
    }
    rest_state = (
        None
        if checks.too_many
        else pull_request_ci.rest_rollup(checks.check_runs, checks.statuses, required)
    )
    if source == "rest":
        group["ci"] = {"state": rest_state, "source": "rest", "head_sha": head}
    else:
        group["ci"] = {"source": "graphql", "head_sha": head, "reason": reason}
        row.graphql_head = head
        row.rest_state = rest_state if not checks.too_many else None
    return group


def _group(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """A group's answer, or ``deferred`` or ``failed`` in its place."""
    try:
        return run()
    except Deferred:
        return {"deferred": True}
    except RateLimited:
        return {"deferred": True, "rate_limited": True}
    except PullRequestError:
        return {"failed": True}


def _revalidate_row(call: _Call, row: _Row) -> None:
    validators = row.validators
    account = row.account
    assert account is not None
    reference = row.reference
    answer = row.answer
    answer |= {"login": account.login, "account": account.kind}
    read_at = metadata.next_read_at()
    endpoint = f"repos/{reference.repository}/pulls/{reference.number}"
    try:
        pull = _get(
            call, account, endpoint, (validators.pull or None) if validators else None, _PULL_JQ
        )
    except Deferred:
        answer |= {"status": "deferred"}
        return
    if pull is None or pull.code not in (200, 304):
        answer["status"] = "missing" if pull is not None and _missing(pull) else "failed"
        return
    known_head = validators.head_sha if validators is not None and validators.head_sha else None
    if pull.code == 304:
        answer |= {"status": "found", "pull": {"read_at": read_at, "unchanged": True}}
        head, base_ref, changed = known_head, (validators.base_ref or None), False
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
        head, base_ref, changed = fields["head_sha"], fields["base_ref"], True
    moved = changed and head != known_head
    if changed or (validators is not None and validators.probe_reviews):
        answer["reviews"] = _group(lambda: _reviews_group(call, row))
    probes_checks = validators is not None and validators.probe_checks
    if head is not None and (moved or _base_changed(validators, base_ref) or probes_checks):
        answer["checks"] = _group(lambda: _checks_group(call, row, head, moved, base_ref))


def _reviews_group(call: _Call, row: _Row) -> dict[str, Any]:
    account = row.account
    assert account is not None
    reference = row.reference
    etag = (row.validators.reviews or None) if row.validators is not None else None
    endpoint = (
        f"repos/{reference.repository}/pulls/{reference.number}/reviews"
        f"?per_page={_REVIEWS_PER_PAGE}"
    )
    read_at = metadata.next_read_at()
    answer = _get(call, account, endpoint, etag, _REVIEWS_JQ)
    if answer is None or answer.code not in (200, 304):
        raise PullRequestError("failed")
    if answer.code == 304:
        return {"read_at": read_at, "unchanged": True}
    reviews = _json(answer)
    if not isinstance(reviews, list):
        raise PullRequestError("failed")
    return {
        "read_at": read_at,
        "etag": answer.etag,
        "reviews": latest_reviews(reviews),
        # Later reviews are on pages no one read: the web takes these from GraphQL instead.
        "truncated": len(reviews) >= _REVIEWS_PER_PAGE,
    }


def _graphql_ci(call: _Call, rows: list[_Row]) -> None:
    """Read CI with GraphQL for the heads it decides that changed: one query per account."""
    by_account: dict[tuple[str, str], list[_Row]] = {}
    for row in rows:
        if row.graphql_head is not None and row.account is not None:
            by_account.setdefault(row.account.key, []).append(row)
    for group in by_account.values():
        account = group[0].account
        assert account is not None
        try:
            if account.key in call.rate_limited:
                raise Deferred
            with request_slot(account.key, "graphql", call.caps, call.deadline):
                rollups = github_lookup.ci_rollups(
                    call.root, [row.reference for row in group], token=account.token
                )
        except Deferred:
            for row in group:
                row.answer["checks"]["ci"]["deferred"] = True
            continue
        except PullRequestError:
            rollups = {}
        for row in group:
            ci = row.answer["checks"]["ci"]
            state, head = rollups.get(row.reference.url, (None, None))
            if head != row.graphql_head:
                # GitHub's head moved since REST read it, or the query failed: ask again later.
                ci["failed"] = True
                continue
            ci["state"] = state
            # Compared only within this call, for the same head, and once both have settled.
            if row.rest_state in ("passing", "failing") and state in ("passing", "failing"):
                ci |= {"rest_state": row.rest_state, "agrees": row.rest_state == state}


def _accounts(
    root: str, references: list[PullRequestRef], caps: dict[str, int], deadline: float
) -> dict[str, _Account | str]:
    """Each URL's account, or why none can be named; looked up once per account per call.

    Each lookup runs ``gh`` (the token, and ``GET /user`` for the active one) under one of the
    host's process permits. One that can't get a permit by ``deadline`` is ``deferred``.
    """
    resolved: dict[tuple[str, str | None], _Account | str] = {}
    accounts: dict[str, _Account | str] = {}
    with metadata.resolve_deadline():
        for reference in references:
            saved = github._config.github_account_preference(github._repo_argument(reference))
            key = (reference.host.lower(), saved or None)
            if key not in resolved:
                try:
                    with process_slot(caps, deadline):
                        found = metadata.account_for(root, reference)
                except Deferred:
                    found = _DEFERRED
                resolved[key] = (
                    found
                    if isinstance(found, str)
                    else _Account(reference.host, found[0], found[1], found[2])
                )
            accounts[reference.url] = resolved[key]
    return accounts


# An account lookup that found no free process permit in time.
_DEFERRED = "deferred"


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
        ``missing``, ``failed`` or ``deferred``), its ``login`` and ``account``, and each
        group it read; ``rate_limit`` as GitHub last said it; and the host's stamp.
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
        accounts = _accounts(root, references, call.caps, call.deadline)
        for row in rows:
            account = accounts[row.reference.url]
            if account == _DEFERRED:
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
