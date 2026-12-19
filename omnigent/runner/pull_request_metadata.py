"""Stamps for the pull request answers the web's metadata client keeps.

A call the web marks with ``pull_request_metadata_sdk`` gets a ``pull_request_metadata`` stamp
on its answer: when the host read GitHub (``read_at``, on this host's clock), which host and
process answered, and which GitHub login the answer was read as. To name that login truly,
a marked call with no account saved for the repository reads with the active account's
token, looked up once at its start, instead of leaving ``gh`` to pick one per command.

A ``GetPullRequest`` stamp describes only the answer's ``pr``, the pull request asked about.
The answer's other parts, such as the ``prs`` list of the session's pull requests, come from
the session's records and aren't read as that login.

An unmarked call runs exactly as before. Nothing here starts a ``gh`` process for one, and
its answer carries no stamp.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

CAPABILITY = "pull_request_metadata.v1"
# This host answers a list-stats call's ``revalidate`` mode; one that only stamps ignores it.
REVALIDATE_CAPABILITY = "pull_request_metadata.revalidate.v1"
STAMP_KEY = "pull_request_metadata"

# The methods that change a pull request: their answer says what GitHub holds once the change
# is made, so its ``read_at`` is taken after it.
CHANGE_METHODS: frozenset[str] = frozenset(
    {
        "UpdateLabels",
        "UpdateReviewers",
        "UpdatePullRequestDetails",
        "SetPullRequestState",
        "SetPullRequestDraft",
        "MergePullRequest",
        "MergePullRequestAsAccount",
    }
)
# The methods whose answers the metadata client records, and so may be marked.
STAMPED_METHODS: frozenset[str] = CHANGE_METHODS | {"GetPullRequest", "GetPullRequestListStats"}

Account = Literal["active", "saved", "env", "chosen"]

# The environment variables gh reads a token from, by kind of host, in its order.
_GITHUB_COM_TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
_ENTERPRISE_TOKEN_VARIABLES = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
# A GitHub login, as GitHub allows them; anything else names no one. As the web's
# ``GITHUB_OWNER``: a managed user's login adds one ``_`` and its enterprise's short code.
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:_[A-Za-z0-9]+)?")
# How long a marked call may spend finding its account before it reads as it would have.
_RESOLVE_SECONDS = 10.0
# A token GitHub wouldn't name isn't asked about again for this long.
_FAILED_LOGIN_SECONDS = 300.0
# A capability check gh couldn't answer is tried again no sooner than this.
_CHECK_RETRY_SECONDS = 60.0

_BOOT_ID = uuid.uuid4().hex
_host_id: str | None = None
_clock_lock = threading.Lock()
_last_read_at = 0
_logins_lock = threading.Lock()
# By the SHA-256 of a token (never the token): the login ``GET /user`` named for it.
_logins: dict[str, str] = {}
# By the SHA-256 of a token: until when (monotonic) a failed ``GET /user`` stands.
_failed_logins: dict[str, float] = {}
_check_lock = threading.Lock()
# Whether this ``gh`` takes ``gh auth token --user``: ``None`` until a check answers.
_token_user_flag: bool | None = None
_check_running = False
_check_started_at: float | None = None


def set_host_id(host_id: str | None) -> None:
    """Record this host's id, which every stamp names. Until then no capability is listed."""
    global _host_id
    _host_id = host_id


def next_read_at() -> int:
    """This process's clock in epoch milliseconds, never earlier than the last one it gave.

    A wall clock that steps back can't make a later read look older than an earlier one.
    """
    global _last_read_at
    with _clock_lock:
        _last_read_at = max(time.time_ns() // 1_000_000, _last_read_at + 1)
        return _last_read_at


def marked(name: str, request: Any) -> bool:
    """Whether the web asked for a stamped answer to this call."""
    return name in STAMPED_METHODS and getattr(request, "pull_request_metadata_sdk", False) is True


def capability_features() -> tuple[str, ...]:
    """The stamps and revalidate capabilities, where this host can name the login it read as.

    Not in a sandbox, whose single broker identity isn't a gh login, nor before the host
    knows its id, nor until a check has found that ``gh auth token --user`` works. Listing
    never runs ``gh`` itself: a check that hasn't answered starts again on its own thread.
    """
    from omnigent.runner import github_resource as github

    if _host_id is None or github._in_sandbox():
        return ()
    if _token_user_flag is None:
        start_capability_check()
        return ()
    return (CAPABILITY, REVALIDATE_CAPABILITY) if _token_user_flag else ()


def start_capability_check() -> threading.Thread | None:
    """Check on a thread of its own whether ``gh auth token`` takes ``--user``.

    Only a definite answer is kept. Nothing starts while a check runs, after one answered,
    or within a minute of one gh couldn't answer.

    :returns: The thread the check runs on, or ``None`` when none started.
    """
    global _check_running, _check_started_at
    with _check_lock:
        recent = (
            _check_started_at is not None
            and time.monotonic() - _check_started_at < _CHECK_RETRY_SECONDS
        )
        if _token_user_flag is not None or _check_running or recent:
            return None
        _check_running = True
        _check_started_at = time.monotonic()
    thread = threading.Thread(
        target=_check_token_user_flag, name="pull-request-metadata-check", daemon=True
    )
    thread.start()
    return thread


def _check_token_user_flag() -> None:
    from omnigent.runner import github_resource as github

    global _token_user_flag, _check_running
    try:
        rc, out, err = github._gh(["auth", "token", "--help"], cwd=str(Path.home()), timeout=5.0)
        if rc is not None:
            with _check_lock:
                _token_user_flag = rc == 0 and "--user" in f"{out}\n{err}"
    finally:
        with _check_lock:
            _check_running = False


def run_marked(
    name: str, root: str, request: Any, operation: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Run a marked call and stamp its answer.

    The answer names its ``login`` and ``account``, or, where the login can't be named
    truly, no login and a ``login_unresolved`` reason, after running the call exactly as an
    unmarked one would.
    """
    change = name in CHANGE_METHODS
    if name == "MergePullRequestAsAccount":
        chosen = getattr(request, "account", "") or ""
        answer, read_at = _timed(operation, change=True)
        if not _LOGIN.fullmatch(chosen):
            return _stamped(answer, read_at, unresolved="chosen_account_invalid")
        return _stamped(answer, read_at, login=chosen, account="chosen")
    if name == "GetPullRequestListStats":
        if getattr(request, "revalidate", False) is True:
            from omnigent.runner import pull_request_revalidate

            return pull_request_revalidate.revalidate(root, request)
        return _list_stats(request, operation)
    return _one_pull_request(root, getattr(request, "pr_url", "") or "", operation, change=change)


def _timed(operation: Callable[[], dict[str, Any]], *, change: bool) -> tuple[dict[str, Any], int]:
    """Run ``operation`` with its ``read_at``: before a read, after a change GitHub made."""
    if change:
        answer = operation()
        return answer, next_read_at()
    read_at = next_read_at()
    return operation(), read_at


def _list_stats(request: Any, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    from omnigent.runner import github_resource as github
    from omnigent.runner.session_prs import PullRequestRef

    references = []
    for url in getattr(request, "pr_urls", []):
        try:
            references.append(PullRequestRef.from_url(url))
        except ValueError:
            continue
    answer, read_at = _timed(operation, change=False)
    if github._in_sandbox():
        return _stamped(answer, read_at, unresolved="sandbox")
    # The batch reads as gh's default account, which isn't the one a saved account's
    # repository is read as elsewhere: no single login names it.
    if any(
        github._config.github_account_preference(github._repo_argument(reference))
        for reference in references
        if reference.provider == "github"
    ):
        return _stamped(answer, read_at, unresolved="saved_account_repository")
    # The batch's own ``viewer { login }`` names who read it.
    viewer = answer.get("reader")
    if not isinstance(viewer, str) or not _LOGIN.fullmatch(viewer):
        return _stamped(answer, read_at, unresolved="viewer_unknown")
    host = references[0].host if references else "github.com"
    return _stamped(answer, read_at, login=viewer, account=_default_account(host))


def _one_pull_request(
    root: str, pr_url: str, operation: Callable[[], dict[str, Any]], *, change: bool
) -> dict[str, Any]:
    from omnigent.runner import github_resource as github
    from omnigent.runner.session_prs import PullRequestRef

    try:
        reference = PullRequestRef.from_url(pr_url)
    except ValueError:
        return _unresolved(operation, "no_pull_request", change=change)
    if github._in_sandbox():
        return _unresolved(operation, "sandbox", change=change)
    if reference.provider != "github":
        return _unresolved(operation, "not_github", change=change)
    if not github._known_github_host(reference.host):
        return _unresolved(operation, "unknown_host", change=change)
    with resolve_deadline():
        resolved = account_for(root, reference)
    if isinstance(resolved, str):
        return _unresolved(operation, resolved, change=change)
    login, account, token = resolved
    with _bound_token(reference.url, token):
        answer, read_at = _timed(operation, change=change)
    return _stamped(answer, read_at, login=login, account=account)


def account_for(root: str, reference: Any) -> tuple[str, Account, str] | str:
    """The login, its kind and its token for one PR, or why none can be named."""
    from omnigent.runner import github_resource as github

    saved = github._config.github_account_preference(github._repo_argument(reference))
    if saved:
        if not _LOGIN.fullmatch(saved):
            return "saved_token_unavailable"
        token = github._gh_auth_token(root, saved, reference.host)
        if token is None:
            return "saved_token_unavailable"
        return saved, "saved", token
    token = github._gh_active_token(root, reference.host)
    if token is None:
        return "active_token_unavailable"
    login = _login_for(root, reference.host, token)
    if login is None:
        return "login_unknown"
    return login, _default_account(reference.host), token


def _login_for(root: str, host: str, token: str) -> str | None:
    """The login ``token`` belongs to, from ``GET /user``.

    A login is kept for the process's life. A definite failure, such as a ``401``, stands for
    five minutes; a call gh couldn't finish, such as one that timed out, isn't kept.
    """
    from omnigent.runner import github_resource as github

    digest = hashlib.sha256(token.encode()).hexdigest()
    with _logins_lock:
        known = _logins.get(digest)
        failed_until = _failed_logins.get(digest)
    if known is not None:
        return known
    if failed_until is not None and time.monotonic() < failed_until:
        return None
    # Its output is read for the login alone, and never logged or passed on.
    rc, out, _ = github._gh(
        ["api", "--hostname", host, "user", "--jq", ".login"], cwd=root, token=token
    )
    login = out.strip() if rc == 0 else ""
    with _logins_lock:
        if _LOGIN.fullmatch(login):
            _logins[digest] = login
            _failed_logins.pop(digest, None)
            return login
        if rc is not None:
            _failed_logins[digest] = time.monotonic() + _FAILED_LOGIN_SECONDS
    return None


def _default_account(host: str) -> Account:
    """``env`` when gh reads its token for ``host`` from the environment, else ``active``.

    gh reads ``GH_TOKEN`` and ``GITHUB_TOKEN`` for github.com and its ``*.ghe.com`` hosts,
    and ``GH_ENTERPRISE_TOKEN`` and ``GITHUB_ENTERPRISE_TOKEN`` for every other host.
    """
    name = host.lower()
    github_com = name == "github.com" or name.endswith(".ghe.com")
    variables = _GITHUB_COM_TOKEN_VARIABLES if github_com else _ENTERPRISE_TOKEN_VARIABLES
    return "env" if any(os.environ.get(variable) for variable in variables) else "active"


def _unresolved(
    operation: Callable[[], dict[str, Any]], reason: str, *, change: bool
) -> dict[str, Any]:
    answer, read_at = _timed(operation, change=change)
    return _stamped(answer, read_at, unresolved=reason)


def _stamped(
    answer: dict[str, Any],
    read_at: int,
    *,
    login: str | None = None,
    account: Account | None = None,
    unresolved: str | None = None,
) -> dict[str, Any]:
    stamp = host_stamp(read_at)
    if login is not None and account is not None:
        stamp |= {"login": login, "account": account}
    else:
        stamp["login_unresolved"] = unresolved or "login_unknown"
    return {**answer, STAMP_KEY: stamp}


def host_stamp(read_at: int) -> dict[str, Any]:
    """The part of a stamp that says when, and by which host and process, GitHub was read."""
    return {"read_at": read_at, "host_id": _host_id, "boot_id": _BOOT_ID}


@contextmanager
def resolve_deadline() -> Iterator[None]:
    from omnigent.runner import github_resource as github

    deadline = time.monotonic() + _RESOLVE_SECONDS
    if (outer := github._gh_deadline.get()) is not None:
        deadline = min(deadline, outer)
    with github._gh_deadline_scope(deadline):
        yield


@contextmanager
def _bound_token(pr_url: str, token: str) -> Iterator[None]:
    """Run every read and write of ``pr_url`` in the block with ``token``."""
    from omnigent.runner import github_resource as github

    binding = github._bound_pr_token.set((pr_url, token))
    try:
        yield
    finally:
        github._bound_pr_token.reset(binding)


def reset_for_tests(*, token_user_flag: bool | None = None) -> None:
    """Forget the cached logins, the capability check and the clock.

    :param token_user_flag: What the capability check is taken to have found.
    """
    global _last_read_at, _token_user_flag, _check_running, _check_started_at
    with _logins_lock:
        _logins.clear()
        _failed_logins.clear()
    with _clock_lock:
        _last_read_at = 0
    with _check_lock:
        _token_user_flag = token_user_flag
        _check_running = False
        _check_started_at = None
