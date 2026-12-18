"""Fill the web's pull request metadata for pull requests it has never seen, with GraphQL.

A pull request the web's metadata client has never seen has no validators, so revalidating it
would read every REST group in full. One aliased GraphQL query reads up to 25 such pull
requests for about one point instead. A ``GetPullRequestListStats`` call the client marks,
without ``revalidate``, is that cold fill:

- each URL is read as the account its repository is read as elsewhere, and the URLs are
  grouped by that account: one query per group, in batches of at most 25;
- each query also reads ``viewer { login }``, which names the login its rows were read as;
- ``fields`` adds list fields to today's stats: title, author, reviewers, labels and the base
  branch's required checks, which the revalidate probes take back.

A row is ``missing`` only when GitHub says the pull request doesn't exist (``NOT_FOUND``) or
SSO hides it (``FORBIDDEN`` naming SAML or SSO); anything else GitHub didn't answer is
``failed``, which never deletes what the web holds.
"""

from __future__ import annotations

import contextvars
import math
import re
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.runner import github_lookup
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner import pull_request_revalidate as revalidate
from omnigent.runner.pull_request_errors import PullRequestError
from omnigent.runner.session_prs import PullRequestRef

BATCH_SIZE = 25
_CALL_SECONDS = 20.0

# The GraphQL each field adds to today's stats.
FIELD_SELECTIONS: dict[int, str] = {
    pb.PULL_REQUEST_LIST_FIELD_TITLE: "title",
    pb.PULL_REQUEST_LIST_FIELD_AUTHOR: "author { login }",
    pb.PULL_REQUEST_LIST_FIELD_REVIEWERS: (
        "reviewRequests(first: 40) { totalCount nodes { requestedReviewer { __typename"
        " ... on User { login } ... on Team { combinedSlug } } } }"
        " latestReviews(first: 20) { totalCount nodes { state author { login } } }"
    ),
    pb.PULL_REQUEST_LIST_FIELD_LABELS: "labels(first: 10) { totalCount nodes { name color } }",
    pb.PULL_REQUEST_LIST_FIELD_REQUIRED_CHECKS: (
        "baseRefName baseRef { branchProtectionRule { requiredStatusCheckContexts } }"
    ),
}

_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"})
_RATE_LIMIT = re.compile(r"\brate limit", re.IGNORECASE)
_SSO = re.compile(r"\b(?:SAML|SSO)\b", re.IGNORECASE)
# The required status checks one pull request may name, and a check name's length.
MAX_REQUIRED_CHECKS = 50
MAX_CHECK_NAME_CHARACTERS = 255
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _valid_check_name(name: str) -> bool:
    """Whether ``name`` can name a required check: 1 to 255 characters, none a control one."""
    return 0 < len(name) <= MAX_CHECK_NAME_CHARACTERS and _CONTROL.search(name) is None


def selection(fields: Iterable[int]) -> str:
    """Today's stats fields, and those ``fields`` add, in the enum's order."""
    extra = [FIELD_SELECTIONS[field] for field in sorted(set(fields))]
    return " ".join([github_lookup.STATS_FIELDS, *extra])


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _nodes(connection: object) -> list[Any]:
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    return nodes if isinstance(nodes, list) else []


def _login(actor: object, pattern: re.Pattern[str] = revalidate.ACTOR) -> str | None:
    login = actor.get("login") if isinstance(actor, dict) else None
    return login if isinstance(login, str) and pattern.fullmatch(login) else None


def _total(connection: object) -> int:
    total = connection.get("totalCount") if isinstance(connection, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) else 0


# Review requests read: enough for the caps on users and on teams together.
_REVIEW_REQUESTS = 2 * revalidate.MAX_REVIEWERS


def _reviewers(node: dict[str, Any]) -> dict[str, Any]:
    """Requested users and teams, as a revalidation's ``pull`` gives them, and latest reviews."""
    users: list[str] = []
    teams: list[str] = []
    requests = node.get("reviewRequests")
    for request in _nodes(requests)[:_REVIEW_REQUESTS]:
        reviewer = request.get("requestedReviewer") if isinstance(request, dict) else None
        if not isinstance(reviewer, dict):
            continue
        if reviewer.get("__typename") == "Team":
            slug = _text(reviewer.get("combinedSlug"))
            if slug is not None and revalidate.TEAM.fullmatch(slug):
                teams.append(slug)
        elif (login := _login(reviewer, metadata._LOGIN)) is not None:
            users.append(login)
    reviews = []
    latest = node.get("latestReviews")
    for review in _nodes(latest)[: revalidate.MAX_REVIEWERS]:
        state = _text(review.get("state")) if isinstance(review, dict) else None
        login = _login(review.get("author")) if isinstance(review, dict) else None
        if state in _REVIEW_STATES and login is not None:
            reviews.append({"login": login, "state": state})
    cap = revalidate.MAX_REVIEWERS
    return {
        "requested_reviewers": users[:cap],
        "requested_teams": teams[:cap],
        "reviewers_truncated": (
            _total(requests) > _REVIEW_REQUESTS or len(users) > cap or len(teams) > cap
        ),
        "reviews": reviews,
        "reviews_truncated": _total(latest) > cap,
    }


def _labels(node: dict[str, Any]) -> dict[str, Any]:
    labels = []
    connection = node.get("labels")
    for label in _nodes(connection)[: revalidate.MAX_LABELS]:
        name = _text(label.get("name")) if isinstance(label, dict) else None
        if name is None or not 0 < len(name) <= revalidate.MAX_LABEL_CHARACTERS:
            continue
        color = _text(label.get("color"))
        labels.append(
            {
                "name": name,
                "color": color if color and revalidate.LABEL_COLOR.fullmatch(color) else None,
            }
        )
    return {"labels": labels, "labels_truncated": _total(connection) > revalidate.MAX_LABELS}


def _required_checks(node: dict[str, Any]) -> dict[str, Any]:
    """The base branch and its rule's required checks, in the revalidate probes' shape.

    A rule that can't be read (none, a repository on rulesets, or one this account can't
    see) or that names more checks than a probe takes back is not known.
    """
    base_ref = _text(node.get("baseRefName"))
    base = node.get("baseRef")
    rule = base.get("branchProtectionRule") if isinstance(base, dict) else None
    contexts = rule.get("requiredStatusCheckContexts") if isinstance(rule, dict) else None
    known = (
        isinstance(contexts, list)
        and len(contexts) <= MAX_REQUIRED_CHECKS
        and all(isinstance(name, str) and _valid_check_name(name) for name in contexts)
    )
    return {
        "base_ref": base_ref,
        "required_checks": list(contexts) if known and isinstance(contexts, list) else [],
        "required_checks_known": known,
    }


def row_fields(
    reference: PullRequestRef, node: dict[str, Any], fields: Iterable[int]
) -> dict[str, Any]:
    """Today's stats of one pull request, and the fields asked for, within the caps."""
    entry = github_lookup.stats_entry(reference, node)
    wanted = set(fields)
    if pb.PULL_REQUEST_LIST_FIELD_TITLE in wanted:
        entry["title"] = (_text(node.get("title")) or "")[: revalidate.MAX_TITLE_CHARACTERS]
    if pb.PULL_REQUEST_LIST_FIELD_AUTHOR in wanted:
        entry["author"] = _login(node.get("author"))
    if pb.PULL_REQUEST_LIST_FIELD_REVIEWERS in wanted:
        entry |= _reviewers(node)
    if pb.PULL_REQUEST_LIST_FIELD_LABELS in wanted:
        entry |= _labels(node)
    if pb.PULL_REQUEST_LIST_FIELD_REQUIRED_CHECKS in wanted:
        entry |= _required_checks(node)
    return entry


def _missing(error: dict[str, Any]) -> bool:
    kind = error.get("type")
    message = _text(error.get("message")) or ""
    return kind == "NOT_FOUND" or (kind == "FORBIDDEN" and _SSO.search(message) is not None)


def _rate_limit_message(response: dict[str, Any], errors: list[dict[str, Any]]) -> bool:
    """Whether an answer without data says the account hit a rate limit.

    A secondary rate limit is a ``403`` whose body is only ``message``, which gh prints.
    """
    messages = [response.get("message"), *(error.get("message") for error in errors)]
    return any(isinstance(text, str) and _RATE_LIMIT.search(text) for text in messages)


def batches(items: list[Any], size: int = BATCH_SIZE) -> list[list[Any]]:
    """``items`` in as few batches of at most ``size`` as hold them, split evenly."""
    if not items:
        return []
    count = math.ceil(len(items) / size)
    per, extra = divmod(len(items), count)
    out: list[list[Any]] = []
    start = 0
    for index in range(count):
        end = start + per + (1 if index < extra else 0)
        out.append(items[start:end])
        start = end
    return out


@dataclass
class _Batch:
    account: revalidate.ReadAccount
    references: list[PullRequestRef]


def _read_batch(
    root: str, batch: _Batch, fields: list[int], caps: dict[str, int], deadline: float
) -> tuple[list[dict[str, Any]], bool]:
    """One query's rows, and whether GitHub said the account is rate limited."""
    account = batch.account
    query, variables = github_lookup.aliased_query(
        batch.references, selection(fields), viewer=True
    )
    read_at = metadata.next_read_at()
    named = {"login": account.login, "account": account.kind, "read_at": read_at}
    try:
        with revalidate.request_slot(account.key, "graphql", caps, deadline):
            response = github_lookup.query_response(
                root, account.host, query, variables, token=account.token
            )
    except revalidate.Deferred:
        return [{"url": ref.url, "status": "deferred", **named} for ref in batch.references], False
    except PullRequestError:
        return [{"url": ref.url, "status": "failed", **named} for ref in batch.references], False
    errors = [error for error in response.get("errors") or [] if isinstance(error, dict)]
    data = response.get("data")
    if any(error.get("type") == "RATE_LIMITED" for error in errors) or (
        not isinstance(data, dict) and _rate_limit_message(response, errors)
    ):
        rows = [
            {"url": ref.url, "status": "failed", "rate_limited": True, **named}
            for ref in batch.references
        ]
        return rows, True
    if not isinstance(data, dict):
        # No data and no rate limit: GitHub refused the query, which names no one.
        return [{"url": ref.url, "status": "failed", **named} for ref in batch.references], False
    viewer = _login(data.get("viewer"), metadata._LOGIN)
    if viewer is None or viewer.lower() != account.login.lower():
        reason = "viewer_unknown" if viewer is None else "viewer_mismatch"
        return [
            {"url": ref.url, "status": "failed", "login_unresolved": reason, "read_at": read_at}
            for ref in batch.references
        ], False
    named["login"] = viewer
    # By alias: whether an error says the pull request is missing.
    missing = {
        str(error["path"][0])
        for error in errors
        if isinstance(error.get("path"), list) and error["path"] and _missing(error)
    }
    rows = []
    for index, reference in enumerate(batch.references):
        repository = data.get(f"p{index}")
        node = repository.get("pullRequest") if isinstance(repository, dict) else None
        if isinstance(node, dict):
            rows.append(
                {
                    "url": reference.url,
                    "status": "found",
                    **named,
                    "fields": row_fields(reference, node, fields),
                }
            )
        else:
            status = "missing" if f"p{index}" in missing else "failed"
            rows.append({"url": reference.url, "status": status, **named})
    return rows, False


def cold_fill(root: str, request: Any) -> dict[str, Any]:
    """Read each named pull request's list fields, one query per account group.

    :param request: A marked ``GetPullRequestListStatsRequest`` without ``revalidate``,
        checked by ``workspace_pull_request_input`` before it arrives.
    :returns: A list answer: a row per pull request, with ``status`` (``found``, ``missing``,
        ``failed`` or ``deferred``), its ``login``, ``account`` and ``read_at``, and for a found
        one its ``fields``; and the host's stamp.
    :raises InvalidPullRequestInput: As the list read does, before any ``gh`` call.
    :raises PullRequestError: For a host the user never set up, before any ``gh`` call.
    """
    references = github_lookup.list_references(list(request.pr_urls))
    fields = [int(field) for field in request.fields]
    stamp = metadata.host_stamp(metadata.next_read_at()) | {"per_row": True}
    caps = revalidate.limits()
    deadline = time.monotonic() + _CALL_SECONDS
    accounts = revalidate.accounts_for(root, references, caps, deadline)
    rows: dict[str, dict[str, Any]] = {}
    groups: dict[tuple[str, str], list[PullRequestRef]] = {}
    by_key: dict[tuple[str, str], revalidate.ReadAccount] = {}
    for reference in references:
        account = accounts[reference.url]
        if account == revalidate.DEFERRED:
            rows[reference.url] = {"url": reference.url, "status": "deferred"}
            continue
        if isinstance(account, str):
            rows[reference.url] = {
                "url": reference.url,
                "status": "failed",
                "login_unresolved": account,
            }
            continue
        groups.setdefault(account.key, []).append(reference)
        by_key[account.key] = account
    work = [
        _Batch(by_key[key], batch) for key, members in groups.items() for batch in batches(members)
    ]
    rate_limited = False
    if work:
        with (
            github._gh_deadline_scope(deadline),
            ThreadPoolExecutor(max_workers=len(work)) as pool,
        ):
            futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    _read_batch,
                    root,
                    batch,
                    fields,
                    caps,
                    deadline,
                )
                for batch in work
            ]
            for future in futures:
                batch_rows, limited = future.result()
                rate_limited = rate_limited or limited
                rows |= {row["url"]: row for row in batch_rows}
    return {
        "object": "list",
        "mode": "cold_fill",
        "data": [rows[reference.url] for reference in references],
        "rate_limited": rate_limited,
        metadata.STAMP_KEY: stamp,
    }
