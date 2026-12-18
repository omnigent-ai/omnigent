"""Stamps for the pull request answers the web's metadata client keeps.

A call the web marks with ``pull_request_metadata_sdk`` gets a ``pull_request_metadata`` stamp
on its answer: when the host read GitHub (``read_at``, on this host's clock), which host and
process answered, and which GitHub login the answer was read as. To name that login truly,
a marked call with no account saved for the repository reads with the active account's
token, looked up once at its start, instead of leaving ``gh`` to pick one per command.

An unmarked call runs exactly as before. Nothing here starts a ``gh`` process for one, and
its answer carries no stamp.
"""

from __future__ import annotations

import functools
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
STAMP_KEY = "pull_request_metadata"

# The methods whose answers the metadata client records, and so may be marked.
STAMPED_METHODS: frozenset[str] = frozenset(
    {
        "GetPullRequest",
        "GetPullRequestListStats",
        "UpdateLabels",
        "UpdateReviewers",
        "UpdatePullRequestDetails",
        "SetPullRequestState",
        "SetPullRequestDraft",
        "MergePullRequest",
        "MergePullRequestAsAccount",
    }
)

Account = Literal["active", "saved", "env", "chosen"]

# The environment variables gh reads a token from, by kind of host, in its order.
_GITHUB_COM_TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
_ENTERPRISE_TOKEN_VARIABLES = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
# A GitHub login, as GitHub allows them; anything else from ``GET /user`` names no one.
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
# How long a marked call may spend finding its account before it reads as it would have.
_RESOLVE_SECONDS = 10.0

_BOOT_ID = uuid.uuid4().hex
_host_id: str | None = None
_clock_lock = threading.Lock()
_last_read_at = 0
_logins_lock = threading.Lock()
# By the SHA-256 of a token (never the token): the login ``GET /user`` named for it.
_logins: dict[str, str] = {}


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
    """The capability, where this host can name the login each answer was read as.

    Not in a sandbox, whose single broker identity isn't a gh login, nor before the host
    knows its id, nor with a ``gh`` too old for ``gh auth token --user``.
    """
    from omnigent.runner import github_resource as github

    if _host_id is None or github._in_sandbox():
        return ()
    return (CAPABILITY,) if _token_user_flag_supported() else ()


@functools.cache
def _token_user_flag_supported() -> bool:
    """Whether ``gh auth token`` takes ``--user``: one local check per host process."""
    from omnigent.runner import github_resource as github

    rc, out, err = github._gh(["auth", "token", "--help"], cwd=str(Path.home()), timeout=5.0)
    return rc == 0 and "--user" in f"{out}\n{err}"


def run_marked(
    name: str, root: str, request: Any, operation: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Run a marked call and stamp its answer.

    The answer names its ``login`` and ``account``, or, where the login can't be named
    truly, no login and a ``login_unresolved`` reason, after running the call exactly as an
    unmarked one would.
    """
    if name == "MergePullRequestAsAccount":
        read_at = next_read_at()
        answer = operation()
        account = getattr(request, "account", "") or None
        return _stamped(answer, read_at, login=account, account="chosen")
    if name == "GetPullRequestListStats":
        return _list_stats(request, operation)
    return _one_pull_request(root, getattr(request, "pr_url", "") or "", operation)


def _list_stats(request: Any, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    from omnigent.runner.session_prs import PullRequestRef

    read_at = next_read_at()
    answer = operation()
    # The batch's own ``viewer { login }`` names who read it, as gh's default account.
    viewer = answer.get("reader")
    if not isinstance(viewer, str) or not _LOGIN.fullmatch(viewer):
        return _stamped(answer, read_at, unresolved="viewer_unknown")
    urls = list(getattr(request, "pr_urls", []))
    host = PullRequestRef.from_url(urls[0]).host if urls else "github.com"
    return _stamped(answer, read_at, login=viewer, account=_default_account(host))


def _one_pull_request(
    root: str, pr_url: str, operation: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    from omnigent.runner import github_resource as github
    from omnigent.runner.session_prs import PullRequestRef

    try:
        reference = PullRequestRef.from_url(pr_url)
    except ValueError:
        return _unresolved(operation, "no_pull_request")
    if reference.provider != "github" or github._in_sandbox():
        return _unresolved(operation, "sandbox" if github._in_sandbox() else "not_github")
    if not github._known_github_host(reference.host):
        return _unresolved(operation, "unknown_host")
    with _resolve_deadline():
        resolved = _account_for(root, reference)
    if isinstance(resolved, str):
        return _unresolved(operation, resolved)
    login, account, token = resolved
    read_at = next_read_at()
    with _bound_token(reference.url, token):
        answer = operation()
    return _stamped(answer, read_at, login=login, account=account)


def _account_for(root: str, reference: Any) -> tuple[str, Account, str] | str:
    """The login, its kind and its token for one PR, or why none can be named."""
    from omnigent.runner import github_resource as github

    saved = github._config.github_account_preference(github._repo_argument(reference))
    if saved:
        token = github._gh_auth_token(root, saved, reference.host)
        if token is None or not _LOGIN.fullmatch(saved):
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
    """The login ``token`` belongs to, from ``GET /user``; only answers that name one are kept."""
    from omnigent.runner import github_resource as github

    digest = hashlib.sha256(token.encode()).hexdigest()
    with _logins_lock:
        known = _logins.get(digest)
    if known is not None:
        return known
    # Its output is read for the login alone, and never logged or passed on.
    rc, out, _ = github._gh(
        ["api", "--hostname", host, "user", "--jq", ".login"], cwd=root, token=token
    )
    login = out.strip() if rc == 0 else ""
    if not _LOGIN.fullmatch(login):
        return None
    with _logins_lock:
        _logins[digest] = login
    return login


def _default_account(host: str) -> Account:
    """``env`` when gh reads its token for ``host`` from the environment, else ``active``."""
    is_github_com = host.lower() == "github.com"
    variables = _GITHUB_COM_TOKEN_VARIABLES if is_github_com else _ENTERPRISE_TOKEN_VARIABLES
    return "env" if any(os.environ.get(name) for name in variables) else "active"


def _unresolved(operation: Callable[[], dict[str, Any]], reason: str) -> dict[str, Any]:
    read_at = next_read_at()
    return _stamped(operation(), read_at, unresolved=reason)


def _stamped(
    answer: dict[str, Any],
    read_at: int,
    *,
    login: str | None = None,
    account: Account | None = None,
    unresolved: str | None = None,
) -> dict[str, Any]:
    stamp: dict[str, Any] = {"read_at": read_at, "host_id": _host_id, "boot_id": _BOOT_ID}
    if login is not None and account is not None:
        stamp |= {"login": login, "account": account}
    else:
        stamp["login_unresolved"] = unresolved or "login_unknown"
    return {**answer, STAMP_KEY: stamp}


@contextmanager
def _resolve_deadline() -> Iterator[None]:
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


def reset_for_tests() -> None:
    """Forget the cached logins, the ``--user`` check and the clock."""
    global _last_read_at
    with _logins_lock:
        _logins.clear()
    with _clock_lock:
        _last_read_at = 0
    # A test may have replaced the check with one that keeps nothing.
    if clear := getattr(_token_user_flag_supported, "cache_clear", None):
        clear()
