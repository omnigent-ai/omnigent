"""Checks on a pull request call's own fields, which the server and the host both make.

The server refuses such a call before it builds a vouch or sends a frame. The host
refuses it again, so a frame from any server is held to the same rules.
"""

from __future__ import annotations

from typing import Any

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.host.git_worktree import WorktreeError, validate_branch_name
from omnigent.runner import github_etag_reads, pr_resource, pull_request_ci
from omnigent.runner.github_lookup import MAX_PULL_REQUEST_URLS
from omnigent.runner.github_review_fields import (
    COMMENT_KINDS,
    COMMENT_REVIEW_EVENT,
    NODE_ID,
    PENDING_EVENTS,
    REACTION_CONTENTS,
    SHA256,
    VERDICT_STATES,
)
from omnigent.runner.github_search import MAX_REVIEWERS
from omnigent.runner.pr_actions import AUTO_MERGE_BATCH_LIMIT

# The largest pull request attachment, a video; the runner checks each type's own limit.
# The call frame carries it base64-encoded, a third larger, under the tunnel's message cap.
MAX_ATTACHMENT_BYTES = pr_resource.MAX_VIDEO_ATTACHMENT_BYTES
# Caps on an upload's other fields, so the largest allowed call still fits one frame.
MAX_ATTACHMENT_NAME_CHARACTERS = 255
MAX_PULL_REQUEST_URL_CHARACTERS = 2048
# GitHub label names are at most 50 characters; a search needs no more than a few.
MAX_LABEL_SEARCH_CHARACTERS = 256
# A login or team name is far shorter; the same cap bounds the other searches.
MAX_SEARCH_CHARACTERS = MAX_LABEL_SEARCH_CHARACTERS
_COMPLETION_KINDS = frozenset({pb.COMPLETION_KIND_MENTION, pb.COMPLETION_KIND_REFERENCE})
MAX_IMAGE_URL_CHARACTERS = 2048
# A ref name's limit on common filesystems.
MAX_BRANCH_NAME_BYTES = 255
# GitHub's limit on a comment or review body, which the host also checks.
MAX_COMMENT_BODY_CHARACTERS = pr_resource._MAX_BODY_CHARS
_BODY_METHODS = frozenset(
    {
        "AddPendingReviewComment",
        "EditComment",
        "SubmitPendingReview",
        "SubmitReview",
        "SubmitReviewVerdict",
        "UpdatePendingReviewComment",
    }
)
_LONG_PULL_REQUEST_URL = (
    f"The pull request URL is longer than {MAX_PULL_REQUEST_URL_CHARACTERS} characters"
)

# Each review method's allowed events; the others carry none.
_EVENTS: dict[str, frozenset[str]] = {
    "SubmitReview": frozenset({COMMENT_REVIEW_EVENT}),
    "SubmitReviewVerdict": frozenset(VERDICT_STATES),
    "SubmitPendingReview": PENDING_EVENTS,
}
# GitHub node IDs a request names, and whether each method requires it.
_NODE_ID_FIELDS: dict[str, dict[str, bool]] = {
    "AddPendingReviewComment": {"pending_review_id": True, "in_reply_to_thread_id": False},
    "UpdatePendingReviewComment": {"pending_review_id": True, "comment_node_id": True},
    "DeletePendingReviewComment": {"pending_review_id": True, "comment_node_id": True},
    "SubmitPendingReview": {"pending_review_id": True},
    "DiscardPendingReview": {"pending_review_id": True},
    "SetReviewThreadResolved": {"thread_id": True},
}
_COMMENT_METHODS = frozenset({"EditComment", "DeleteComment", "AddReaction", "RemoveReaction"})
_DIGEST_METHODS = frozenset({"EditComment", "UpdatePendingReviewComment"})
INVALID_INPUT_REASON = "invalid_input"


class PullRequestRefused(ConnectError):
    """A refused pull request call, with the machine-readable reason a client reads.

    :ivar reason: e.g. ``"comment_changed"``, or ``None`` when there's no reason.
    """

    def __init__(self, code: Code, message: str, reason: str | None) -> None:
        super().__init__(code, message)
        self.reason = reason


def _auto_merge_refusal(request: Any) -> str | None:
    """Why an auto-merge batch can't be vouched for, before the server checks each PR."""
    if not 1 <= len(request.pull_requests) <= AUTO_MERGE_BATCH_LIMIT:
        return f"Enable auto-merge for 1 to {AUTO_MERGE_BATCH_LIMIT} pull requests at once"
    for item in request.pull_requests:
        if not item.pr_url:
            return "Name each pull request to merge automatically"
        if len(item.pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS:
            return (
                f"The pull request URL is longer than {MAX_PULL_REQUEST_URL_CHARACTERS} characters"
            )
    return None


def refuse_unserved_request(method: str, request: Any) -> None:
    """Refuse a request for something this API doesn't do, before any other work.

    :param method: The method's name, e.g. ``"SetPullRequestAccount"``.
    :param request: Its request message.
    :raises PullRequestRefused: INVALID_ARGUMENT, with the message and ``invalid_input``.
    """
    reason: str | None = None
    if method == "SetPullRequestAccount":
        # Without a PR the account and remote would change for the whole workspace.
        if not request.pr_url:
            reason = "Expected a pull request URL"
        elif request.remote:
            reason = "Changing the base repository isn't available here"
    elif method == "MergePullRequestAsAccount":
        # Without an account the merge would run as the saved one, not the confirmed one.
        if not request.account.strip():
            reason = "Expected an account to merge as"
    elif method == "ListLabels" and len(request.text) > MAX_LABEL_SEARCH_CHARACTERS:
        reason = f"The label search is longer than {MAX_LABEL_SEARCH_CHARACTERS} characters"
    elif method in {"SearchReviewers", "SearchCompletions"}:
        reason = _search_refusal(method, request)
    elif method == "LookupPullRequest":
        reason = _named_url_refusal(request.pr_url)
    elif method == "GetPullRequestListStats":
        reason = (
            _list_stats_refusal(request.pr_urls)
            or _revalidate_refusal(request)
            or _fields_refusal(request)
        )
    elif method == "ListBranchPullRequests":
        reason = _branch_refusal(request.branch)
    elif (
        method == "GetPullRequestNativeStack"
        and len(request.pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS
    ):
        reason = _LONG_PULL_REQUEST_URL
    elif method == "EnableAutoMerge":
        reason = _auto_merge_refusal(request)
    elif method == "ReadPullRequestImage":
        if not request.image_url:
            reason = "Expected an image URL"
        elif len(request.image_url) > MAX_IMAGE_URL_CHARACTERS:
            reason = f"The image URL is longer than {MAX_IMAGE_URL_CHARACTERS} characters"
        elif len(request.pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS:
            reason = _LONG_PULL_REQUEST_URL
    elif method == "UploadAttachment":
        if not request.name.strip():
            reason = "Expected the file's name"
        elif len(request.name) > MAX_ATTACHMENT_NAME_CHARACTERS:
            reason = f"The file's name is longer than {MAX_ATTACHMENT_NAME_CHARACTERS} characters"
        elif len(request.pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS:
            reason = _LONG_PULL_REQUEST_URL
        elif not request.content:
            reason = "The attachment is empty"
        elif len(request.content) > MAX_ATTACHMENT_BYTES:
            reason = f"The attachment is larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB"
    else:
        reason = _review_refusal(method, request)
    if reason is not None:
        raise PullRequestRefused(Code.INVALID_ARGUMENT, reason, INVALID_INPUT_REASON)


def _search_refusal(method: str, request: Any) -> str | None:
    """Why a reviewer or completion search's fields are malformed, or ``None``."""
    if len(request.text) > MAX_SEARCH_CHARACTERS:
        return f"The search is longer than {MAX_SEARCH_CHARACTERS} characters"
    if len(request.pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS:
        return _LONG_PULL_REQUEST_URL
    if method == "SearchReviewers" and not 0 <= request.page_size <= MAX_REVIEWERS:
        return f"Ask for at most {MAX_REVIEWERS} reviewers"
    if method == "SearchCompletions" and request.kind not in _COMPLETION_KINDS:
        return "Choose what to complete: people or pull requests"
    return None


def _named_url_refusal(pr_url: str) -> str | None:
    if not pr_url:
        return "Expected a pull request URL"
    if len(pr_url) > MAX_PULL_REQUEST_URL_CHARACTERS:
        return _LONG_PULL_REQUEST_URL
    return None


def _list_stats_refusal(pr_urls: Any) -> str | None:
    """Why a list-stats read can't be sent: no URLs, too many, or one empty or too long."""
    if not 1 <= len(pr_urls) <= MAX_PULL_REQUEST_URLS:
        return f"Ask for 1 to {MAX_PULL_REQUEST_URLS} pull requests"
    return next(filter(None, (_named_url_refusal(url) for url in pr_urls)), None)


def _revalidate_refusal(request: Any) -> str | None:
    """Why a list-stats call's revalidation fields are malformed, or ``None``."""
    validators = getattr(request, "validators", None) or {}
    revalidate = getattr(request, "revalidate", False) is True
    if (revalidate or validators) and getattr(
        request, "pull_request_metadata_sdk", False
    ) is not True:
        return "Revalidation is only for the pull request metadata client"
    if validators and not revalidate:
        return "Validators need revalidate"
    urls = set(request.pr_urls)
    for url, entry in validators.items():
        if url not in urls:
            return "Each validator must name a pull request the call asks about"
        reason = _validators_refusal(entry)
        if reason is not None:
            return reason
    return None


# The list fields a cold fill can read, by their enum values.
_LIST_FIELDS = frozenset(
    {
        pb.PULL_REQUEST_LIST_FIELD_TITLE,
        pb.PULL_REQUEST_LIST_FIELD_AUTHOR,
        pb.PULL_REQUEST_LIST_FIELD_REVIEWERS,
        pb.PULL_REQUEST_LIST_FIELD_LABELS,
        pb.PULL_REQUEST_LIST_FIELD_REQUIRED_CHECKS,
    }
)


def _fields_refusal(request: Any) -> str | None:
    """Why a list-stats call's cold-fill ``fields`` are malformed, or ``None``."""
    fields = list(getattr(request, "fields", None) or [])
    if not fields:
        return None
    if getattr(request, "pull_request_metadata_sdk", False) is not True:
        return "List fields are only for the pull request metadata client"
    if getattr(request, "revalidate", False) is True:
        return "Ask for list fields or revalidate, not both"
    if any(field not in _LIST_FIELDS for field in fields):
        return "Expected each list field to be title, author, reviewers, labels or required checks"
    if len(set(fields)) != len(fields):
        return "Ask for each list field once"
    return None


def _validators_refusal(entry: Any) -> str | None:
    etags = [entry.pull, entry.reviews, entry.status, *entry.check_runs]
    if any(etag and not github_etag_reads.valid_entity_tag(etag) for etag in etags):
        return "Expected each ETag to be an entity tag of at most 512 characters"
    if entry.head_sha and not github_etag_reads.COMMIT_SHA.fullmatch(entry.head_sha):
        return "Expected head_sha to be a full commit SHA"
    if len(entry.check_runs) > github_etag_reads.MAX_CHECK_RUN_PAGES:
        return f"Expected at most {github_etag_reads.MAX_CHECK_RUN_PAGES} check-run ETags"
    if entry.check_runs and not entry.head_sha:
        return "Check-run ETags need the head they belong to"
    if len(entry.required_checks) > pull_request_ci.MAX_REQUIRED_CHECKS:
        return f"Expected at most {pull_request_ci.MAX_REQUIRED_CHECKS} required checks"
    for name in entry.required_checks:
        if not pull_request_ci.valid_check_name(name):
            longest = pull_request_ci.MAX_CHECK_NAME_CHARACTERS
            return (
                f"Expected each required check to be 1 to {longest} "
                "characters, with no control characters"
            )
    if entry.base_ref:
        return _branch_refusal(entry.base_ref)
    return None


def _branch_refusal(branch: str) -> str | None:
    """Why ``branch`` can't name a branch, by git's ref rules and its length limit."""
    if len(branch.encode()) > MAX_BRANCH_NAME_BYTES:
        return f"The branch name is longer than {MAX_BRANCH_NAME_BYTES} bytes"
    # ``git check-ref-format --branch`` refuses it; it names the checkout, not a branch.
    if branch == "HEAD":
        return "branch name must not be 'HEAD'"
    try:
        validate_branch_name(branch)
    except WorktreeError as exc:
        return str(exc)
    return None


def _review_refusal(method: str, request: Any) -> str | None:
    """Why a review or comment change's fields are malformed, or ``None``."""
    if method in _EVENTS and request.event not in _EVENTS[method]:
        return f"Expected event to be one of {', '.join(sorted(_EVENTS[method]))}"
    for field, required in _NODE_ID_FIELDS.get(method, {}).items():
        value = getattr(request, field)
        if (value or required) and not NODE_ID.fullmatch(value):
            return f"{field} isn't a GitHub ID"
    if method in _COMMENT_METHODS:
        if request.kind not in COMMENT_KINDS:
            return "Expected kind to be issue or review"
        if request.comment_id < 1:
            return "Expected a comment id"
    if method in {"AddReaction", "RemoveReaction"} and request.content not in REACTION_CONTENTS:
        return "Expected a GitHub reaction, such as THUMBS_UP"
    if method in _DIGEST_METHODS and not SHA256.fullmatch(request.expected_body_sha256):
        return "Expected the text's SHA-256"
    if method in _BODY_METHODS and len(request.body) > MAX_COMMENT_BODY_CHARACTERS:
        return f"A comment can be at most {MAX_COMMENT_BODY_CHARACTERS} characters"
    return None
