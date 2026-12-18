"""Provider-neutral orchestration of the session pull request panel.

Decides which pull request a request is about (the selected or first tracked
PR, else the PR of the workspace's branch) and which git provider serves it,
and keeps the session's tracked PRs and their cached titles. Every step that
talks to a forge goes through that provider's
:class:`~omnigent.runner.git_providers.PullRequestFacet`.

Servers that track a session's PRs vouch for the PR a request targets
(:func:`server_tracking`), so it is served even if this host never recorded it.
"""

from __future__ import annotations

import contextvars
import dataclasses
import functools
import logging
import re
import subprocess
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any, ParamSpec, TypeVar

from filelock import Timeout as FileLockTimeout

from omnigent.git_providers import (
    ParsedRemote,
    host_of,
    load_facet,
    provider,
    provider_display,
    providers,
    resolve_remote,
)
from omnigent.host.identity_env import in_managed_sandbox
from omnigent.runner import github_etag_reads, pr_reports
from omnigent.runner import github_review_fields as review_fields
from omnigent.runner.git_providers import (
    PR_DIFF_OBJECT,
    AccountMergeFacet,
    CommitCompareFacet,
    CommitsFacet,
    PinnedRevisionFacet,
    ProviderCapabilities,
    PullRequestFacet,
    PullRequestStatus,
    PullRequestStatusFacet,
    ReviewerRef,
    ReviewThreadsFacet,
    local_git,
    offered_capabilities,
    unsupported_remote_info,
    with_offered_capabilities,
)
from omnigent.runner.pull_request_errors import SandboxAccountError
from omnigent.runner.session_prs import (
    ASSOCIATION_REPLY,
    PullRequestRef,
    SessionPrRegistry,
    SessionPullRequest,
)
from omnigent.runtime.filesystem_registry import _git_timeout_seconds

_logger = logging.getLogger(__name__)

# Whether the server vouches for the request's PR, and its first PR for requests that select none.
_SERVER_TRACKING: ContextVar[tuple[bool, str | None]] = ContextVar(
    "server_tracked_pull_request", default=(False, None)
)

# Cache failed lookups too so inaccessible PRs do not add work to every poll.
_PR_TITLE_CACHE_SECONDS = 300.0
_PR_TITLE_TIMEOUT_RETRY_SECONDS = 15.0
_PR_TITLE_LOOKUP_SECONDS = 2.0
# Leave headroom for persistence and the runner proxy's ten-second response limit.
_PR_TITLE_REQUEST_SECONDS = 8.0
# A git config key that pins a workspace to one provider id.
_PROVIDER_CONFIG_KEY = "omnigent.gitprovider"
# GitHub allows at most 100 labels on a pull request, so no larger edit can apply.
_MAX_LABEL_EDIT = 100
_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})
# A full SHA-1 or SHA-256 commit id; ``gh`` would reject an abbreviation.
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Bounds one reviewer edit's request body; the panel sends one reviewer at a time.
_MAX_REVIEWER_EDIT = 100
# GitHub's limits on a pull request's title and description.
_MAX_TITLE_CHARS = 256
_MAX_BODY_CHARS = 65536
# GitHub's image limit. Videos may be 100 MB there, but the server and host
# tunnels each carry the file base64-encoded (a third larger) in one 100 MB frame.
_MAX_IMAGE_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_VIDEO_ATTACHMENT_BYTES = 70 * 1024 * 1024
# Leading bytes of each media type GitHub accepts as an attachment, with its extension.
_ATTACHMENT_SIGNATURES: tuple[tuple[int, bytes, str, str], ...] = (
    (0, b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (0, b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (0, b"GIF87a", "image/gif", "gif"),
    (0, b"GIF89a", "image/gif", "gif"),
    (0, b"\x1a\x45\xdf\xa3", "video/webm", "webm"),
)
# ISO media files (``ftyp`` at byte 4) name their format in the next four bytes;
# only video brands count, so HEIC and AVIF photos aren't sent as MP4.
_QUICKTIME_BRAND = b"qt  "
_MP4_BRANDS = frozenset(
    (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ")
)

_DISCOVERY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pr-discovery")
_DISCOVERY_LOCK = Lock()
_DISCOVERY_JOBS: dict[tuple[str, str, str | None], Future[dict[str, Any]]] = {}
_DISCOVERY_RESULT_LIMIT = 128

# Panel polls share forge reads; see :func:`cached_pr_info`.
_PANEL_READ_FRESH_SECONDS = 5.0
_PANEL_READ_STALE_SECONDS = 60.0
_PANEL_READ_LIMIT = 64
_PANEL_READ_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pr-panel-read")
_PANEL_READ_LOCK = Lock()
# Every panel write bumps this, so no read that began before the write is served after it.
# Only the runner caches; the host serves edits only while it is offline (see drop_panel_reads).
_panel_read_generation = 0

# The server's ``github_read_budget`` flag for the running request; unset outside one.
_GITHUB_READ_BUDGET: ContextVar[bool | None] = ContextVar("github_read_budget", default=None)
# The last stamp a server request brought, for work no request started.
_last_read_budget = True

_P = ParamSpec("_P")
_T = TypeVar("_T")


@dataclass(frozen=True)
class _PanelRead:
    """One :func:`pr_info` read that identical panel requests share."""

    generation: int
    registry_version: object
    started_at: float
    result: Future[dict[str, Any]]


_PANEL_READS: OrderedDict[tuple[object, ...], _PanelRead] = OrderedDict()
_RUNNING_PANEL_READS: dict[tuple[object, ...], _PanelRead] = {}


def drop_panel_reads() -> None:
    """Make every panel request wait for a read that starts later, e.g. after a reconnect."""
    global _panel_read_generation
    with _PANEL_READ_LOCK:
        _panel_read_generation += 1
    # A write can change what no ETag probe sees, such as review requests.
    github_etag_reads.forget_all()


def _invalidates_panel_reads(function: Callable[_P, _T]) -> Callable[_P, _T]:
    """Make panel requests after ``function`` returns wait for a read that starts later."""

    @functools.wraps(function)
    def write(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return function(*args, **kwargs)
        finally:
            drop_panel_reads()

    return write


@dataclass(frozen=True)
class ProviderResolution:
    """The git provider that serves a request.

    :ivar provider: The provider id, or ``None`` when no provider is registered.
        A tracked PR or the ``omnigent.gitprovider`` setting can name a provider
        without a pull request facet.
    :ivar remote_host: The tracked PR's host, else the host of the workspace's
        first network remote; the unsupported-remote payload names it.
    :ivar unclaimed: The workspace has a network remote, but no provider with a
        pull request facet claims one, so the first registered provider serves it.
    """

    provider: str | None
    remote_host: str | None = None
    unclaimed: bool = False


def _git_output(argv: list[str], *, cwd: str) -> tuple[int | None, str]:
    """Run a read-only ``git`` command; the return code is ``None`` when git cannot run."""
    try:
        result = subprocess.run(
            ["git", *argv], cwd=cwd, capture_output=True, timeout=_git_timeout_seconds()
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return result.returncode, result.stdout.decode("utf-8", errors="replace")


def _remote_urls(root: str) -> list[str]:
    """Return each remote's first configured URL, ``origin`` first, then in config order."""
    remotes = local_git.remote_urls(lambda argv: _git_output(argv, cwd=root))
    return [url for _, url in remotes]


def _configured_provider(root: str) -> str | None:
    """Return the repository's ``omnigent.gitprovider`` value, lower-cased, if set.

    Global and system config are ignored, so one setting cannot re-route every workspace.
    """
    rc, out = _git_output(["config", "--local", "--get", _PROVIDER_CONFIG_KEY], cwd=root)
    return (out.strip().lower() or None) if rc == 0 else None


def _workspace_providers(root: str) -> list[ProviderResolution]:
    """Find every provider in the checkout, retaining the preferred display order."""
    urls = _remote_urls(root)
    first_host = next((host for url in urls if (host := host_of(url))), None)
    configured = _configured_provider(root)
    found = {configured: ProviderResolution(configured, first_host)} if configured else {}
    for url in urls:
        parsed = resolve_remote(url)
        if parsed is not None and parsed.provider not in found:
            try:
                facet = _facet(parsed.provider)
            except Exception:  # optional integrations must not hide other remotes
                _logger.warning("Could not load git provider %s", parsed.provider, exc_info=True)
                continue
            if facet is not None:
                found[parsed.provider] = ProviderResolution(parsed.provider, first_host)
    if found:
        return list(found.values())
    # No provider with a facet claims a remote, e.g. an ssh host alias; the first
    # provider's CLI may still resolve it.
    fallback = next(iter(providers()), None)
    return [
        ProviderResolution(
            fallback.id if fallback is not None else None,
            first_host,
            unclaimed=first_host is not None,
        )
    ]


def _keeps_provider_workspace_repo(workspace_repo: Any, preferred: ParsedRemote | None) -> bool:
    """Whether a provider-named workspace repo is on the preferred remote's host."""
    # An unrecognized preferred remote (ssh alias, IP, unknown host) can't vouch for
    # it; the same host can name another repo, e.g. a fork's upstream.
    return (
        isinstance(workspace_repo, dict)
        and preferred is not None
        and str(workspace_repo.get("host") or "").lower() == preferred.host
    )


# gh's base-repo order among remotes when none is resolved; others follow in config order.
_GH_REMOTE_RANK = {"upstream": 0, "github": 1, "origin": 2}


def _add_workspace_repo(root: str, info: dict[str, Any]) -> None:
    """Name the checkout's own repo from local config, or vet the provider's.

    Precedence: gh's resolved base, then the remote gh would pick on origin's host.
    Tracked PRs don't count toward the local pick. An unrecognized preferred remote
    names no workspace repo.
    """

    def run(argv: list[str]) -> tuple[int | None, str]:
        return _git_output(argv, cwd=root)

    urls = local_git.remote_urls(run)
    if not urls:
        return
    resolved = local_git.remote_settings(run, "gh-resolved")
    base_url = next((url for name, url in urls if resolved.get(name) == "base"), None)
    # Origin comes first; if unrecognized, a recognized upstream must not stand in for it.
    preferred = resolve_remote(base_url or urls[0][1])
    if "workspace_repo" in info:
        # gh falls back to a github.com remote when it doesn't know origin's host.
        if not _keeps_provider_workspace_repo(info["workspace_repo"], preferred):
            del info["workspace_repo"]
        return
    if preferred is None:
        return
    parsed = preferred
    if base_url is None:
        # A remote on another host must not move the workspace off origin's host,
        # e.g. a github.com upstream or mirror of an Enterprise checkout.
        same_host = [
            (name, remote)
            for name, url in urls
            if (remote := resolve_remote(url)) is not None and remote.host == preferred.host
        ]
        parsed = min(same_host, key=lambda item: _GH_REMOTE_RANK.get(item[0].lower(), 3))[1]
    info["workspace_repo"] = {"name_with_owner": parsed.repository, "host": parsed.host}


def _workspace_provider(root: str) -> ProviderResolution:
    """Choose the default display provider; discovery still visits every provider."""
    return _workspace_providers(root)[0]


def _resolve(root: str, reference: PullRequestRef | None) -> ProviderResolution:
    """Resolve ``reference``'s provider, else the workspace's own."""
    if reference is not None:
        return ProviderResolution(reference.provider, reference.host)
    return _workspace_provider(root)


def resolve_provider(
    root: str, *, session_id: str | None = None, pr_url: str | None = None
) -> ProviderResolution:
    """Return the git provider that serves a panel request.

    In order: the selected or first tracked PR's provider; the repository's own
    ``omnigent.gitprovider`` git config value; the first remote (``origin``,
    then the others in config order) claimed by a provider with a pull request
    facet. Otherwise the first registered provider serves the workspace, and
    the resolution is ``unclaimed`` when the workspace has a network remote.

    :param root: Absolute workspace path.
    :param session_id: Session whose tracked PRs come first, if any.
    :param pr_url: The selected PR, which must be tracked by the session.
    :raises ValueError: If ``pr_url`` is not associated with the session.
    """
    return _resolve(root, _default_pr(session_id, pr_url))


def _facet(provider_id: str | None) -> PullRequestFacet | None:
    """Return the provider's pull request facet, or ``None`` when it has none."""
    return load_facet(provider_id, "pull_requests") if provider_id else None


def _serving_facet(root: str, reference: PullRequestRef | None) -> PullRequestFacet | None:
    """Return the facet for ``reference``, else for the workspace's own provider."""
    return _facet(_resolve(root, reference).provider)


@contextmanager
def github_read_budget_scope(stamp: object, etag_reads: object = None) -> Iterator[None]:
    """Read GitHub in the block as the server's ``github_read_budget`` stamp says.

    :param stamp: The request's ``github_read_budget`` value: ``False`` (``"false"`` or
        ``"0"`` in a query string) turns it off; anything else, including an older server's
        missing value, leaves it on.
    :param etag_reads: The request's ``github_etag_reads`` value, on only when stamped on
        and with ``github_read_budget`` on; see :func:`github_etag_reads.scope`.
    """
    global _last_read_budget
    off = stamp is False or (isinstance(stamp, str) and stamp.strip().lower() in ("false", "0"))
    if stamp is not None:
        _last_read_budget = not off
    token = _GITHUB_READ_BUDGET.set(not off)
    try:
        with github_etag_reads.scope(False if off else etag_reads):
            yield
    finally:
        _GITHUB_READ_BUDGET.reset(token)


def github_read_budget_on() -> bool:
    """Whether GitHub is read sparingly now.

    Inside a server request, as its stamp says (see :func:`github_read_budget_scope`). Work no
    request started, such as an agent's tool call, a background title lookup or the reconnect
    catch-up, follows the last stamp any request brought, so the flag turned off reaches it
    with the server's next GitHub request; before any, it is on, the flag's default.
    """
    stamped = _GITHUB_READ_BUDGET.get()
    return _last_read_budget if stamped is None else stamped


def forget_read_budget() -> None:
    """Forget the last stamp, as before any request; for tests."""
    global _last_read_budget
    _last_read_budget = True


@contextmanager
def server_tracking(server_tracked: object, default_pr_url: object = None) -> Iterator[None]:
    """Serve the PR the server tracks for the session, even if this host never recorded it.

    :param server_tracked: The request's ``server_tracked`` value; servers that
        track the session's PRs send ``True`` (``"1"`` in a query string).
    :param default_pr_url: The server's first PR, served when the request selects none.
    """
    tracked = server_tracked is True or server_tracked in ("1", "true")
    default = default_pr_url if tracked and isinstance(default_pr_url, str) else None
    token = _SERVER_TRACKING.set((tracked, default or None))
    try:
        yield
    finally:
        _SERVER_TRACKING.reset(token)


def _selected_pr(session_id: str, pr_url: str) -> SessionPullRequest:
    reference = PullRequestRef.from_url(pr_url)
    tracked, _ = _SERVER_TRACKING.get()
    try:
        entries = SessionPrRegistry(session_id).list()
    except ValueError:
        if not tracked:
            raise
        entries = []
    for entry in entries:
        if entry.url == reference.url:
            return entry
    if tracked:
        now = time.time()
        return SessionPullRequest(
            **reference.model_dump(),
            relationship="attached",
            source="server",
            first_seen_at=now,
            last_seen_at=now,
        )
    raise ValueError("This pull request is not associated with the session")


def _default_pr(session_id: str | None, pr_url: str | None) -> SessionPullRequest | None:
    if session_id is None:
        return None
    pr_url = pr_url or _SERVER_TRACKING.get()[1]
    if pr_url:
        return _selected_pr(session_id, pr_url)
    entries = SessionPrRegistry(session_id).list()
    return entries[0] if entries else None


def _cannot_serve(info: dict[str, Any], capabilities: ProviderCapabilities) -> bool:
    """Whether a provider's workspace info shows that it cannot serve the workspace.

    True when no repository resolved and the panel offers no other account to try.
    """
    auth = info.get("auth")
    if info.get("available") is not True or not isinstance(auth, dict):
        return False
    repo = info.get("repo")
    if info.get("pr") is not None or (isinstance(repo, dict) and repo.get("name_with_owner")):
        return False
    accounts = auth.get("accounts")
    several_accounts = isinstance(accounts, list) and len(accounts) > 1
    return not (capabilities.account_switching and several_accounts)


def _workspace_info(root: str, resolution: ProviderResolution | None = None) -> dict[str, Any]:
    """Info for the workspace's branch, or the unsupported-remote payload."""
    resolution = resolution or _workspace_provider(root)
    facet = _facet(resolution.provider)
    if facet is None:
        return unsupported_remote_info(resolution.remote_host or "")
    info = facet.workspace_info(root)
    if resolution.unclaimed and _cannot_serve(
        info, offered_capabilities(facet, resolution.remote_host)
    ):
        return unsupported_remote_info(resolution.remote_host or "")
    return with_offered_capabilities(info, facet, resolution.remote_host)


def _reference_info(root: str, reference: PullRequestRef) -> dict[str, Any]:
    """Info for one tracked PR, or the unsupported payload when its provider has no facet."""
    try:
        facet = _facet(reference.provider)
        if facet is None:
            return {**unsupported_remote_info(reference.host), "selected_pr_url": reference.url}
        return with_offered_capabilities(
            facet.reference_info(root, reference), facet, reference.host
        )
    except Exception:  # retain the selector and healthy providers on failure
        _logger.warning("Git provider %s failed PR lookup", reference.provider, exc_info=True)
        return {
            **unsupported_remote_info(reference.host),
            "reason": "provider_unavailable",
            "provider": reference.provider,
            "selected_pr_url": reference.url,
            "warnings": ["Could not load this pull request. Refresh to retry."],
        }


def _summary_info(
    root: str,
    reference: SessionPullRequest,
    registry: SessionPrRegistry,
    entries: list[SessionPullRequest],
    request_deadline: float,
) -> dict[str, Any]:
    """The tracked GitHub PRs' states alone, for the server's lists.

    Carries no ``prs`` or ``tracking_available``, so the server keeps its tracked
    list as is. ``pr`` is ``None`` when GitHub could not say or the request budget
    ran out first, and the server then keeps the state it has; ``pr_states`` holds
    the other PRs read. Every read ends by ``request_deadline``.
    """
    # github_pr_state imports github_resource, which imports this module at load time.
    from omnigent.runner import github_pr_state, github_resource

    tracked = {entry.url: entry for entry in entries}
    if reference.url not in tracked:
        # A server-selected PR the registry does not hold keeps its read time apart.
        try:
            checked_at = registry.unlisted_checked_at(reference.url)
        except (OSError, ValueError, FileLockTimeout):
            checked_at = 0
        tracked[reference.url] = reference.model_copy(update={"title_checked_at": checked_at})
    # The longest-unchecked PR goes first, so the budget never skips the same ones. The
    # check times live in the session's registry, so other sessions cannot evict them.
    order = sorted(tracked.values(), key=lambda pr: (pr.title_checked_at, pr.url != reference.url))
    now = time.time()
    selected: dict[str, Any] | None = None
    states: list[dict[str, Any]] = []
    titles: dict[str, str | None] = {}
    with github_resource._gh_deadline_scope(request_deadline):
        for entry in order:
            if time.monotonic() >= request_deadline:
                break  # The rest keep their stored states until the next refresh.
            state = github_pr_state.reference_state(root, entry)
            title = state.get("title") if state is not None else None
            titles[entry.url] = title if isinstance(title, str) else None
            if entry.url == reference.url:
                selected = state
            elif state is not None:
                states.append(state)
    try:
        # A failed read counts as a timed-out title lookup, which a full read retries soon.
        registry.update_titles(
            titles,
            timestamp=now,
            timed_out_urls=[url for url, title in titles.items() if title is None],
        )
    except (OSError, ValueError, FileLockTimeout):
        _logger.debug("Could not cache session PR titles", exc_info=True)
    return {
        "object": "session.github.info",
        "available": True,
        "provider": reference.provider,
        "selected_pr_url": reference.url,
        "pr": selected,
        "pr_states": states,
    }


# Marks a discovery result whose provider failed; ``pr_info`` leaves it out of its answer.
_DISCOVERY_FAILED = "discovery_failed"


def _discovery_info(root: str, resolution: ProviderResolution) -> dict[str, Any]:
    try:
        return _workspace_info(root, resolution)
    except Exception:  # one unavailable forge must not hide the others
        _logger.warning("Git provider %s failed discovery", resolution.provider, exc_info=True)
        return {
            **unsupported_remote_info(resolution.remote_host or ""),
            "provider": resolution.provider,
            "warnings": [
                f"{resolution.provider} pull request discovery failed. Refresh to retry."
            ],
            _DISCOVERY_FAILED: True,
        }


def _pr_title(pr: object) -> str | None:
    """Return the stripped title of an info payload's ``pr``, or ``None``."""
    title = pr.get("title") if isinstance(pr, dict) else None
    if not isinstance(title, str):
        return None
    return title.strip() or None


def _title_facets(root: str, entries: list[SessionPullRequest]) -> dict[str, PullRequestFacet]:
    """Map each tracked provider whose titles can be looked up now to its facet."""
    facets: dict[str, PullRequestFacet] = {}
    for provider_id in dict.fromkeys(entry.provider for entry in entries):
        try:
            facet = _facet(provider_id)
            if facet is not None and facet.titles_available(root):
                facets[provider_id] = facet
        except Exception:  # optional titles must not hide the selected PR
            _logger.warning(
                "Git provider %s could not prepare PR title lookup", provider_id, exc_info=True
            )
    return facets


def _session_prs_with_titles(
    root: str,
    info: dict[str, Any],
    registry: SessionPrRegistry,
    entries: list[SessionPullRequest],
    request_deadline: float,
) -> list[dict[str, Any]]:
    facets = _title_facets(root, entries)
    now = time.time()
    titles: dict[str, str | None] = {}
    # States looked up during this request, which the server stores as of its request.
    statuses: dict[str, PullRequestStatus] = {}
    timed_out_urls: set[str] = set()
    pending: list[SessionPullRequest] = []
    for entry in entries:
        if entry.provider not in facets:
            continue
        cache_seconds = (
            _PR_TITLE_TIMEOUT_RETRY_SECONDS
            if entry.title_lookup_timed_out
            else _PR_TITLE_CACHE_SECONDS
        )
        stale = now - entry.title_checked_at >= cache_seconds
        if entry.url == info.get("selected_pr_url"):
            title = _pr_title(info.get("pr"))
            if stale or (title is not None and title != entry.title):
                titles[entry.url] = title
        elif stale:
            pending.append(entry)

    # Short-backoff retries must not starve PRs that have waited longer or never ran.
    pending.sort(key=lambda entry: entry.title_checked_at)
    deadline = min(request_deadline, time.monotonic() + _PR_TITLE_LOOKUP_SECONDS)

    def fetch_title(
        entry: SessionPullRequest,
    ) -> tuple[str, str | None, bool, PullRequestStatus | None] | None:
        if time.monotonic() >= deadline:
            return None
        facet = facets[entry.provider]
        try:
            # The same request a title lookup makes also carries the state, when the
            # provider can return both.
            if isinstance(facet, PullRequestStatusFacet):
                status, timed_out = facet.pr_status(root, entry, deadline)
                return entry.url, status.title if status else None, timed_out, status
            title, timed_out = facet.pr_title(root, entry, deadline)
        except Exception:  # keep the existing cache when an optional lookup fails
            _logger.warning("Git provider %s failed in pr_title", entry.provider, exc_info=True)
            return None
        return entry.url, title, timed_out, None

    may_cache = time.monotonic() < request_deadline
    if pending and time.monotonic() < deadline:
        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as executor:
            for result in executor.map(fetch_title, pending):
                if result is not None:
                    url, title, timed_out, status = result
                    titles[url] = title
                    if timed_out:
                        timed_out_urls.add(url)
                    if status is not None and status.state is not None:
                        statuses[url] = status
    if titles and may_cache:
        try:
            registry.update_titles(titles, timestamp=now, timed_out_urls=timed_out_urls)
        except (OSError, ValueError, FileLockTimeout):
            _logger.debug("Could not cache session PR titles", exc_info=True)

    return _listed_prs(entries, titles, statuses)


def _listed_prs(
    entries: list[SessionPullRequest],
    titles: dict[str, str | None],
    statuses: dict[str, PullRequestStatus],
) -> list[dict[str, Any]]:
    """The ``prs`` of a ``session.github.info`` payload, with the titles and states looked up."""
    return [
        {
            **entry.model_dump(),
            "title": titles.get(entry.url) or entry.title,
            "provider_display": provider_display(entry.provider),
            **(
                {"state": status.state, "is_draft": status.is_draft}
                if (status := statuses.get(entry.url)) is not None
                else {}
            ),
        }
        for entry in entries
    ]


def _associate_discovered_pr(
    root: str, registry: SessionPrRegistry, candidate: dict[str, Any], timestamp: float
) -> None:
    pr = candidate.get("pr")
    if isinstance(pr, dict) and isinstance(pr.get("url"), str):
        try:
            inferred = PullRequestRef.from_url(pr["url"])
            if inferred.provider != candidate.get("provider"):
                raise ValueError("Discovery returned a different provider's pull request")
            registry.record(
                [inferred], relationship="inferred", source="branch", timestamp=timestamp
            )
            pr_reports.notify(registry.session_id)
            if any(entry.url == inferred.url for entry in registry.list()):
                candidate["selected_pr_url"] = inferred.url
                try:
                    facet = _facet(inferred.provider)
                    if facet is not None:
                        facet.on_inferred_pr(root, inferred)
                    title = _pr_title(pr)
                    if title is not None:
                        registry.update_titles({inferred.url: title})
                except Exception:  # metadata cannot undo a valid association
                    _logger.warning("Could not cache discovered PR metadata", exc_info=True)
            else:
                candidate["pr"] = None
                candidate.pop("selected_pr_url", None)
        except Exception:  # failed optional inference preserves selected PRs
            _logger.warning("Could not associate discovered pull request", exc_info=True)
            candidate["pr"] = None
            candidate.pop("selected_pr_url", None)
            candidate.setdefault("warnings", []).append("Could not associate this pull request.")


# (session, checkout, pushed state) already checked, so repeat git calls cost one local read.
_CHECKED_CHECKOUTS: OrderedDict[tuple[str, str, str], None] = OrderedDict()
_CHECKED_CHECKOUTS_LOCK = Lock()


def infer_checkout_pr(session_id: str, checkout: str) -> None:
    """Infer the PR of *checkout*'s branch, as the panel does for the workspace's.

    Agents often push from a checkout other than the session workspace, such as a
    worktree. Discovery runs once per pushed commit: until a remote-tracking ref
    points at HEAD, the branch has no PR to find.
    """
    try:
        code, pushed = _git_output(
            [
                "for-each-ref",
                "--points-at=HEAD",
                "--format=%(objectname) %(refname)",
                "refs/remotes/",
            ],
            cwd=checkout,
        )
        if code != 0 or not pushed.strip():
            return
        key = (session_id, checkout, pushed)
        with _CHECKED_CHECKOUTS_LOCK:
            if key in _CHECKED_CHECKOUTS:
                return
            _CHECKED_CHECKOUTS[key] = None
            while len(_CHECKED_CHECKOUTS) > 1024:
                _CHECKED_CHECKOUTS.popitem(last=False)
        registry = SessionPrRegistry(session_id)
        for resolution in _workspace_providers(checkout):
            candidate = _discovery_info(checkout, resolution)
            pr = candidate.get("pr")
            # Recording again would demote a PR the session already attached or worked on.
            if isinstance(pr, dict) and any(e.url == pr.get("url") for e in registry.list()):
                continue
            _associate_discovered_pr(checkout, registry, candidate, time.time())
    except Exception:  # optional inference must never affect the tool call
        _logger.warning("Could not infer the PR of %s", checkout, exc_info=True)


def _background_discovery(
    root: str, session_id: str, resolution: ProviderResolution
) -> Future[dict[str, Any]]:
    """Share discovery across polls until a request collects its result."""
    key = (root, session_id, resolution.provider)

    def discover() -> dict[str, Any]:
        candidate = _discovery_info(root, resolution)
        _associate_discovered_pr(root, SessionPrRegistry(session_id), candidate, time.time())
        return candidate

    with _DISCOVERY_LOCK:
        existing = _DISCOVERY_JOBS.get(key)
        if existing is not None:
            return existing
        # Bound completed results for sessions that are no longer polled.
        for stale_key in list(_DISCOVERY_JOBS):
            if len(_DISCOVERY_JOBS) < _DISCOVERY_RESULT_LIMIT:
                break
            if _DISCOVERY_JOBS[stale_key].done():
                del _DISCOVERY_JOBS[stale_key]
        future = _DISCOVERY_POOL.submit(discover)
        _DISCOVERY_JOBS[key] = future
    return future


def pr_info(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    summary: bool = False,
) -> dict[str, Any]:
    """Read the selected session PR and discover untracked providers from all remotes.

    :param root: Absolute workspace path.
    :param session_id: Session whose tracked PRs to list; ``None`` reads only
        the workspace branch's PR.
    :param pr_url: The selected PR, which must be tracked by the session.
    :param summary: Read only the tracked GitHub
        PRs' states, draft flags and titles, skipping discovery and the tracked
        PRs' list. Sessions tracking no PR, or a PR on another provider, get the
        full read.
    :returns: A ``session.github.info`` payload.
    """
    if session_id is None:
        info = _workspace_info(root)
        provider_id = info.get("provider")
        info["provider_display"] = (
            provider_display(provider_id) if isinstance(provider_id, str) else None
        )
        _add_workspace_repo(root, info)
        return info
    request_deadline = time.monotonic() + _PR_TITLE_REQUEST_SECONDS
    registry = SessionPrRegistry(session_id)
    entries = registry.list()
    default_url = pr_url or _SERVER_TRACKING.get()[1]
    reference = (
        _selected_pr(session_id, default_url) if default_url else entries[0] if entries else None
    )
    if (
        summary
        and reference is not None
        and all(entry.provider == "github" for entry in [reference, *entries])
    ):
        return _summary_info(root, reference, registry, entries, request_deadline)
    tracked_providers = {entry.provider for entry in entries}
    if reference is not None:
        tracked_providers.add(reference.provider)
    resolutions = (
        []
        if pr_url
        else [
            resolution
            for resolution in _workspace_providers(root)
            if resolution.provider not in tracked_providers
        ]
    )
    discovered: list[dict[str, Any]] = []
    discovery_incomplete = False
    if not resolutions:
        assert reference is not None
        info = _reference_info(root, reference)
    elif reference is not None:
        pending = [
            (value, _background_discovery(root, session_id, value)) for value in resolutions
        ]
        info = _reference_info(root, reference)
        # Collect quick results; slow forges will appear on a subsequent poll.
        deadline = time.monotonic() + 0.1
        for resolution, future in pending:
            with suppress(FutureTimeout):
                discovered.append(future.result(timeout=max(0, deadline - time.monotonic())))
                with _DISCOVERY_LOCK:
                    key = (root, session_id, resolution.provider)
                    if _DISCOVERY_JOBS.get(key) is future:
                        del _DISCOVERY_JOBS[key]
        discovery_incomplete = len(discovered) < len(pending)
    elif len(resolutions) == 1:
        discovered = [_discovery_info(root, resolutions[0])]
        info = discovered[0]
    else:
        # Each provider enforces its request budget; unrelated forges run concurrently.
        with ThreadPoolExecutor(max_workers=min(4, len(resolutions))) as pool:
            discovered = list(pool.map(lambda value: _discovery_info(root, value), resolutions))
            info = discovered[0]
    if reference is None:
        discovered_at = time.time()
        for candidate in discovered:
            _associate_discovered_pr(root, registry, candidate, discovered_at)
    entries = registry.list()
    if reference is None:
        info = next((candidate for candidate in discovered if candidate.get("pr")), info)
    for candidate in discovered:
        # Overlapping reads share a background discovery's result, so it is only read here.
        if candidate.get(_DISCOVERY_FAILED) is True:
            discovery_incomplete = True
        if candidate is not info:
            info.setdefault("discovery_warnings", []).extend(candidate.get("warnings", []))
    info.pop(_DISCOVERY_FAILED, None)
    if discovery_incomplete:
        # The server then retries discovery on its next refresh instead of a summary.
        info["discovery_incomplete"] = True
    info["prs"] = _session_prs_with_titles(root, info, registry, entries, request_deadline)
    info["tracking_available"] = True
    if not pr_url:
        # Explicit PR reads must not touch local git; chat reads the base query.
        _add_workspace_repo(root, info)
    provider_id = info.get("provider")
    info["provider_display"] = (
        provider_display(provider_id) if isinstance(provider_id, str) else None
    )
    return info


def _lists_tracked_prs(payload: dict[str, Any], registry: SessionPrRegistry) -> bool:
    """Whether ``payload`` lists the session's tracked PRs as the registry holds them now."""
    try:
        tracked = [(entry.url, entry.relationship) for entry in registry.list()]
    except ValueError:
        return False
    listed = payload.get("prs")
    return isinstance(listed, list) and tracked == [
        (entry.get("url"), entry.get("relationship"))
        for entry in listed
        if isinstance(entry, dict)
    ]


def _run_panel_read(
    key: tuple[object, ...], read: _PanelRead, root: str, session_id: str, pr_url: str | None
) -> None:
    """Run one shared read; its outcome reaches every request that waits for it."""
    payload: dict[str, Any] | None = None
    try:
        payload = pr_info(root, session_id=session_id, pr_url=pr_url)
    except BaseException as exc:  # noqa: BLE001 - re-raised to each waiting request
        read.result.set_exception(exc)
    else:
        read.result.set_result(payload)
    registry = SessionPrRegistry(session_id)
    version = registry.version()
    # The read's own title cache writes change the files; a PR linked meanwhile must show.
    try:
        current = payload is not None and (
            version == read.registry_version or _lists_tracked_prs(payload, registry)
        )
    except Exception:  # an unreadable registry keeps the read out of the cache, not running
        _logger.debug("Could not check a panel read against the PR registry", exc_info=True)
        current = False
    with _PANEL_READ_LOCK:
        if _RUNNING_PANEL_READS.get(key) is read:
            del _RUNNING_PANEL_READS[key]
        latest = _PANEL_READS.get(key)
        if (
            current
            and read.generation == _panel_read_generation
            and (latest is None or latest.started_at <= read.started_at)
        ):
            _PANEL_READS[key] = dataclasses.replace(read, registry_version=version)
            _PANEL_READS.move_to_end(key)
            while len(_PANEL_READS) > _PANEL_READ_LIMIT:
                _PANEL_READS.popitem(last=False)


def _served(read: _PanelRead, requested_at: float) -> dict[str, Any]:
    """Return a copy of ``read``'s payload, aged when the read began before the request."""
    payload = dict(read.result.result())
    if (age := requested_at - read.started_at) > 0:
        payload["cache_age_s"] = round(age, 3)
    return payload


def cached_pr_info(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    allow_cached: bool = False,
    account_rights: bool = False,
) -> dict[str, Any]:
    """Serve :func:`pr_info`, letting panel polls share forge reads.

    Without ``allow_cached`` the request reads the forge now, as :func:`pr_info`
    does, and its result is kept for polls. A poll joins a running read of the
    same tracked PRs; a result under :data:`_PANEL_READ_FRESH_SECONDS` old answers
    it as is, and one under :data:`_PANEL_READ_STALE_SECONDS` old answers it while
    one background read replaces it. After a panel write or a change to the
    session's tracked PRs, polls wait for a new read. A payload from a read that
    began before the request carries ``cache_age_s``, the seconds between.

    :param root: Absolute workspace path.
    :param session_id: Session whose tracked PRs to list; ``None`` reads uncached.
    :param pr_url: The selected PR, which must be tracked by the session.
    :param allow_cached: The caller polls again soon, so an answer one read old will be corrected.
    :param account_rights: Whether to include what the host's account may do with each comment,
        which a server asks for only for the session's owner. Every read fetches them, so one
        cached answer serves both kinds of reader; each answer handed back drops them unless asked.
    :returns: A ``session.github.info`` payload.
    """
    if session_id is None:
        return _with_account_rights(pr_info(root, pr_url=pr_url), account_rights)
    key = (root, session_id, pr_url, _SERVER_TRACKING.get())
    version = SessionPrRegistry(session_id).version()
    requested_at = time.monotonic()
    with _PANEL_READ_LOCK:
        generation = _panel_read_generation
        done = _PANEL_READS.get(key) if allow_cached else None
        if done is not None and (
            done.generation != generation
            or done.registry_version != version
            or requested_at - done.started_at >= _PANEL_READ_STALE_SECONDS
        ):
            del _PANEL_READS[key]
            done = None
        if done is not None and requested_at - done.started_at < _PANEL_READ_FRESH_SECONDS:
            return _with_account_rights(_served(done, requested_at), account_rights)
        running = _RUNNING_PANEL_READS.get(key)
        start = (
            not allow_cached
            or running is None
            or running.generation != generation
            or running.registry_version != version
        )
        if start:
            running = _PanelRead(generation, version, requested_at, Future())
            _RUNNING_PANEL_READS[key] = running
    assert running is not None
    if start:
        read = functools.partial(_run_panel_read, key, running, root, session_id, pr_url)
        if done is None:
            read()
        else:
            _PANEL_READ_POOL.submit(contextvars.copy_context().run, read)
    return _with_account_rights(_served(done or running, requested_at), account_rights)


def _with_account_rights(info: dict[str, Any], account_rights: bool) -> dict[str, Any]:
    """``info`` with the host account's comment rights only for a caller that asked for them."""
    return info if account_rights else review_fields.info_without_account_rights(info)


@_invalidates_panel_reads
def update_session_pr(
    root: str, session_id: str, url: str, action: str, *, reply: str | None = None
) -> dict[str, Any]:
    """Attach a PR the host can read, or remember that the user removed one.

    :param reply: :data:`ASSOCIATION_REPLY` answers with the session's associations: an attach
        makes only the provider's access check, and a remove calls no provider. The panel's next
        read loads the details. Anything else answers with a full :func:`pr_info` read.
    :raises ValueError: If the provider cannot read the PR, has no pull request
        support, the registry is busy, or ``action`` is unknown.
    """
    reference = PullRequestRef.from_url(url)
    registry = SessionPrRegistry(session_id)
    associations_only = reply == ASSOCIATION_REPLY
    try:
        if action == "attach":
            facet = _facet(reference.provider)
            if facet is None:
                descriptor = provider(reference.provider)
                name = descriptor.display_name if descriptor else reference.provider
                raise ValueError(f"{name} pull requests are not supported")
            status = facet.verify_accessible(root, reference)
            registry.record([reference], relationship="attached", source="user")
            if associations_only:
                return _association_reply(registry, selected=reference.url, status=status)
            return _with_account_rights(
                pr_info(root, session_id=session_id, pr_url=reference.url), False
            )
        if action == "remove":
            registry.remove(reference.url)
            if associations_only:
                return _association_reply(registry)
            return _with_account_rights(pr_info(root, session_id=session_id), False)
    except FileLockTimeout as exc:
        raise ValueError("PR tracking is busy; try again.") from exc
    raise ValueError("Expected attach or remove")


def _association_reply(
    registry: SessionPrRegistry,
    *,
    selected: str | None = None,
    status: PullRequestStatus | None = None,
) -> dict[str, Any]:
    """The session's PRs as the registry holds them, with what the access check read.

    :param selected: The PR just attached, which the reply selects.
    :param status: That PR's title and state from its access check, cached as a title lookup.
    """
    if selected is not None and status is not None and status.title is not None:
        try:
            registry.update_titles({selected: status.title})
        except (OSError, ValueError, FileLockTimeout):
            _logger.debug("Could not cache a linked PR's title", exc_info=True)
    statuses = (
        {selected: status}
        if selected is not None and status is not None and status.state is not None
        else {}
    )
    info: dict[str, Any] = {
        "reply": ASSOCIATION_REPLY,
        "tracking_available": True,
        "prs": _listed_prs(registry.list(), {}, statuses),
    }
    if selected is not None:
        info["selected_pr_url"] = selected
    return info


@_invalidates_panel_reads
def set_pr_preference(
    root: str,
    *,
    account: str | None = None,
    remote: str | None = None,
    session_id: str | None = None,
    pr_url: str | None = None,
    account_rights: bool = False,
) -> dict[str, Any]:
    """Apply an account and/or base remote choice, then return refreshed info.

    With ``pr_url`` the account applies to that PR; otherwise both apply to the
    workspace. A choice goes to the provider only when its capabilities include
    it, so an unsupported choice changes nothing.

    :param account: Account to prefer, ``None`` to leave it, or empty to clear it.
    :param remote: Base remote to set, or ``None`` to leave the base unchanged.
    :param account_rights: Whether to include what the host's account may do with each comment.
    :returns: The refreshed :func:`pr_info` payload.
    :raises SandboxAccountError: For a login chosen on a sandbox host, before anything is read or
        saved: its writes run as its own identity, whatever login is saved. Clearing the saved
        login (an empty ``account``) still goes, as it changes no write.
    """
    if account and in_managed_sandbox():
        raise SandboxAccountError()
    reference = _selected_pr(session_id, pr_url) if pr_url and session_id else None
    resolution = _resolve(root, reference)
    facet = _facet(resolution.provider)
    if facet is not None:
        capabilities = offered_capabilities(facet, resolution.remote_host)
        account = account if capabilities.account_switching else None
        remote = remote if capabilities.base_remote_selection else None
        if account is not None or remote:
            facet.set_preference(root, reference, account=account, remote=remote)
    if reference is not None:
        return _with_account_rights(
            pr_info(root, session_id=session_id, pr_url=pr_url), account_rights
        )
    return _with_account_rights(pr_info(root, session_id=session_id), account_rights)


def _capable_target(
    session_id: str | None,
    pr_url: str | None,
    *,
    capable: Callable[[ProviderCapabilities], bool],
    unselected: str,
    unsupported: str,
) -> tuple[PullRequestFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must pass ``capable``.

    :param unselected: Message when no PR is selected.
    :param unsupported: Message with a ``{kind}`` placeholder, such as
        ``"GitLab merge request"``, when the provider lacks the capability.
    """
    if not session_id or not pr_url:
        raise ValueError(unselected)
    reference = _selected_pr(session_id, pr_url)
    facet = _facet(reference.provider)
    if facet is None or not capable(offered_capabilities(facet, reference.host)):
        display = provider_display(reference.provider)
        kind = (
            f"{display['display_name']} {display['request_name']}"
            if display
            else f"{reference.provider} pull request"
        )
        raise ValueError(unsupported.format(kind=kind))
    return facet, reference


def _label_target(
    session_id: str | None, pr_url: str | None
) -> tuple[PullRequestFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must support label editing."""
    return _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.label_editing,
        unselected="Select a pull request to edit its labels",
        unsupported="Editing {kind} labels is not supported",
    )


def _reviewer_target(
    session_id: str | None, pr_url: str | None
) -> tuple[PullRequestFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must support reviewer editing."""
    return _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.reviewer_editing,
        unselected="Select a pull request to edit its reviewers",
        unsupported="Editing {kind} reviewers is not supported",
    )


def _merge_target(
    session_id: str | None, pr_url: str | None
) -> tuple[PullRequestFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must support merging."""
    return _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.merging,
        unselected="Select a pull request to merge",
        unsupported="Merging a {kind} is not supported",
    )


def _label_names(value: object, field: str) -> list[str]:
    """Return a request field's label names, without case-insensitive repeats, in order.

    GitHub label names ignore case, so the first spelling sent is kept.
    """
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(name, str) and name.strip() for name in value
    ):
        raise ValueError(f"Expected {field} to be a list of label names")
    unique: dict[str, str] = {}
    for name in value:
        unique.setdefault(name.casefold(), name)
    return list(unique.values())


def pr_labels(
    root: str, *, session_id: str | None = None, pr_url: str | None = None, text: str = ""
) -> dict[str, Any]:
    """List the labels the selected PR's repository offers, or those matching ``text``.

    :raises ValueError: Without a selected tracked PR, or when its provider
        cannot edit labels.
    """
    facet, reference = _label_target(session_id, pr_url)
    return facet.repo_labels(root, reference, text=text.strip())


@_invalidates_panel_reads
def update_pr_labels(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    add: object = (),
    remove: object = (),
) -> dict[str, Any]:
    """Add and remove labels on the selected PR.

    :param add: Names of existing repository labels to add.
    :param remove: Names of labels to remove; one the PR lacks is ignored.
    :returns: A ``session.github.pr_labels`` with the PR's resulting labels.
    :raises ValueError: On an empty, overlapping, or oversized edit, a removal
        named ``.`` or ``..``, without a selected tracked PR, or when the
        provider refuses the change.
    """
    add_names = _label_names(add, "add")
    remove_names = _label_names(remove, "remove")
    if not add_names and not remove_names:
        raise ValueError("Expected labels to add or remove")
    if {name.casefold() for name in add_names} & {name.casefold() for name in remove_names}:
        raise ValueError("A label cannot be both added and removed")
    # A removal names the label in the URL path, where these are dot segments.
    if {".", ".."} & set(remove_names):
        raise ValueError("Remove labels named . or .. on GitHub")
    if len(add_names) + len(remove_names) > _MAX_LABEL_EDIT:
        raise ValueError(f"Edit at most {_MAX_LABEL_EDIT} labels at once")
    facet, reference = _label_target(session_id, pr_url)
    return facet.edit_labels(root, reference, add=add_names, remove=remove_names)


def pr_merge_options(
    root: str, *, session_id: str | None = None, pr_url: str | None = None
) -> dict[str, Any]:
    """Return the merge methods the selected PR's repository allows.

    :raises ValueError: Without a selected tracked PR, or when its provider cannot merge.
    """
    facet, reference = _merge_target(session_id, pr_url)
    return facet.merge_options(root, reference)


def _merge_request(merge_method: object, expected_head: object) -> tuple[str, str]:
    """Validate a merge's method and head, which must reach the provider unchanged."""
    if not isinstance(merge_method, str) or merge_method not in _MERGE_METHODS:
        raise ValueError("Expected merge_method to be merge, squash, or rebase")
    if not isinstance(expected_head, str) or not _COMMIT_SHA.fullmatch(expected_head):
        raise ValueError("Expected expected_head to be the pull request's head commit SHA")
    return merge_method, expected_head


@_invalidates_panel_reads
def merge_pr(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    merge_method: object = None,
    expected_head: object = None,
) -> dict[str, Any]:
    """Merge the selected PR, only while its head is still ``expected_head``.

    :param merge_method: ``merge``, ``squash``, or ``rebase``.
    :param expected_head: The full head commit SHA the user reviewed.
    :returns: A ``session.github.pr_merge``.
    :raises ValueError: On an unknown method or malformed SHA, without a
        selected tracked PR, or when the provider refuses the merge.
    """
    method, head = _merge_request(merge_method, expected_head)
    facet, reference = _merge_target(session_id, pr_url)
    return facet.merge(root, reference, merge_method=method, expected_head=head)


@_invalidates_panel_reads
def merge_pr_as(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    merge_method: object = None,
    expected_head: object = None,
    account: object = None,
) -> dict[str, Any]:
    """Merge like :func:`merge_pr`, as ``account``, the account the user confirmed.

    The merge runs as ``account`` even when the panel's view of the saved account
    is stale, and ``account`` becomes the PR's account for later requests.

    :raises ValueError: Also on a missing account, or when the provider can't
        merge as a chosen account. It never merges as the saved account instead.
    """
    method, head = _merge_request(merge_method, expected_head)
    if not isinstance(account, str) or not account.strip():
        raise ValueError("Expected account to be an account login")
    facet, reference = _merge_target(session_id, pr_url)
    capabilities = offered_capabilities(facet, reference.host)
    if not (
        capabilities.account_switching
        and capabilities.merge_as_account
        and isinstance(facet, AccountMergeFacet)
    ):
        raise ValueError("This provider can't merge as a chosen account.")
    facet.set_preference(root, reference, account=account, remote=None)
    return facet.merge_as(
        root, reference, merge_method=method, expected_head=head, account=account
    )


@_invalidates_panel_reads
def disable_pr_auto_merge(
    root: str, *, session_id: str | None = None, pr_url: str | None = None
) -> dict[str, Any]:
    """Turn off the selected PR's auto-merge.

    :returns: A ``session.github.pr_merge``.
    :raises ValueError: Without a selected tracked PR, when its provider cannot
        merge, or when the provider refuses.
    """
    facet, reference = _merge_target(session_id, pr_url)
    return facet.disable_auto_merge(root, reference)


def _reviewer_refs(value: object, field: str) -> list[ReviewerRef]:
    """Return a request field's ``{login, kind}`` reviewers, without case-insensitive repeats.

    GitHub logins and team slugs ignore case, so the first spelling sent is kept.
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"Expected {field} to be a list of reviewers")
    unique: dict[tuple[str, str], ReviewerRef] = {}
    for item in value:
        login = item.get("login") if isinstance(item, dict) else None
        kind = item.get("kind") if isinstance(item, dict) else None
        if not isinstance(login, str) or not login.strip() or kind not in ("user", "team"):
            raise ValueError(f"Expected {field} to be a list of reviewers")
        unique.setdefault((kind, login.casefold()), ReviewerRef(login=login.strip(), kind=kind))
    return list(unique.values())


def pr_review_candidates(
    root: str, *, session_id: str | None = None, pr_url: str | None = None
) -> dict[str, Any]:
    """List the users and teams a review of the selected PR can be requested from.

    :raises ValueError: Without a selected tracked PR, or when its provider
        cannot edit reviewers.
    """
    facet, reference = _reviewer_target(session_id, pr_url)
    return facet.review_candidates(root, reference)


@_invalidates_panel_reads
def update_pr_reviewers(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    add: object = (),
    remove: object = (),
) -> dict[str, Any]:
    """Request reviews on the selected PR and withdraw pending requests.

    :param add: ``{login, kind}`` users and teams to request a review from; one
        who already reviewed is asked again.
    :param remove: ``{login, kind}`` reviewers whose pending request to withdraw;
        one without a request is ignored.
    :returns: A ``session.github.pr_reviewers`` with the PR's resulting reviewers.
    :raises ValueError: On an empty, overlapping, or oversized edit, without a
        selected tracked PR, or when the provider refuses the change.
    """
    add_refs = _reviewer_refs(add, "add")
    remove_refs = _reviewer_refs(remove, "remove")
    if not add_refs and not remove_refs:
        raise ValueError("Expected reviewers to add or remove")
    if {(ref.kind, ref.login.casefold()) for ref in add_refs} & {
        (ref.kind, ref.login.casefold()) for ref in remove_refs
    }:
        raise ValueError("A reviewer cannot be both added and removed")
    if len(add_refs) + len(remove_refs) > _MAX_REVIEWER_EDIT:
        raise ValueError(f"Edit at most {_MAX_REVIEWER_EDIT} reviewers at once")
    facet, reference = _reviewer_target(session_id, pr_url)
    return facet.edit_reviewers(root, reference, add=add_refs, remove=remove_refs)


def _comment_body(body: object) -> str:
    """Validate Markdown consistently for conversation comments and review replies."""
    if not isinstance(body, str):
        raise ValueError("Expected body to be a string")
    if not body.strip():
        raise ValueError("A comment cannot be empty")
    if len(body) > _MAX_BODY_CHARS:
        raise ValueError(f"A comment can be at most {_MAX_BODY_CHARS} characters")
    return body


def _review_target(
    session_id: str | None, pr_url: str | None, *, replying: bool = False, creating: bool = False
) -> tuple[ReviewThreadsFacet, SessionPullRequest]:
    facet, reference = _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: (
            capabilities.review_thread_creation
            if creating
            else capabilities.review_thread_replies
            if replying
            else capabilities.review_threads
        ),
        unselected="Select a pull request to read or reply to a conversation",
        unsupported="Review conversations on {kind} are not supported",
    )
    if not isinstance(facet, ReviewThreadsFacet):
        raise ValueError("This provider does not support review conversations")
    return facet, reference


def _review_identifier(value: str) -> str:
    if not value or len(value) > 1024 or any(character.isspace() for character in value):
        raise ValueError("Invalid review conversation identifier or cursor")
    return value


def pr_review_threads(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    after: str = "",
    head_sha: str = "",
    base_sha: str = "",
    account_rights: bool = False,
) -> dict[str, Any]:
    """Read published conversations, requiring pinned revisions for pagination.

    :param account_rights: Whether to include what the host's account may do and did, which
        a server asks for only for the session's owner. An older server never asks, and shows
        the page to anyone.
    """
    facet, reference = _review_target(session_id, pr_url)
    if after and (not _COMMIT_SHA.fullmatch(head_sha) or not _COMMIT_SHA.fullmatch(base_sha)):
        raise ValueError("Expected full head and base commit SHAs")
    page = facet.review_threads(
        root,
        reference,
        after=_review_identifier(after) if after else "",
        head_sha=head_sha,
        base_sha=base_sha,
    )
    return page if account_rights else review_fields.threads_without_account_rights(page)


def pr_review_thread_comments(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    thread_id: str,
    after: str,
    account_rights: bool = False,
) -> dict[str, Any]:
    """Read additional replies from a conversation on the selected PR; see above."""
    facet, reference = _review_target(session_id, pr_url)
    page = facet.review_thread_comments(
        root, reference, thread_id=_review_identifier(thread_id), after=_review_identifier(after)
    )
    return page if account_rights else review_fields.comments_without_account_rights(page)


@_invalidates_panel_reads
def reply_to_pr_review_thread(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    thread_id: str,
    body: object = None,
) -> dict[str, Any]:
    """Post a validated reply through the selected PR's provider."""
    comment_body = _comment_body(body)
    facet, reference = _review_target(session_id, pr_url, replying=True)
    return facet.reply_to_review_thread(
        root, reference, thread_id=_review_identifier(thread_id), body=comment_body
    )


@_invalidates_panel_reads
def create_pr_review_thread(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    body: object = None,
    anchor: object = None,
) -> dict[str, Any]:
    """Publish a new conversation on a line or same-side range at a known revision."""
    comment_body = _comment_body(body)
    facet, reference = _review_target(session_id, pr_url, creating=True)
    if not isinstance(anchor, dict):
        raise ValueError("Select lines in the diff before commenting")
    path = anchor.get("path")
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError("Expected a repository-relative file path")
    if not isinstance(anchor.get("side"), str) or anchor["side"] not in {"LEFT", "RIGHT"}:
        raise ValueError("Select lines on one side of the diff")
    line, start = anchor.get("line"), anchor.get("start_line")
    if (
        type(line) is not int
        or line < 1
        or (start is not None and (type(start) is not int or start < 1 or start >= line))
    ):
        raise ValueError("Expected a positive line or increasing line range")
    for field in ("head_sha", "base_sha"):
        if not isinstance(anchor.get(field), str) or not _COMMIT_SHA.fullmatch(anchor[field]):
            raise ValueError("Expected full head and base commit SHAs")
    return facet.create_review_thread(
        root,
        reference,
        body=comment_body,
        anchor={
            key: anchor.get(key)
            for key in ("path", "side", "line", "start_line", "head_sha", "base_sha")
        },
    )


@_invalidates_panel_reads
def create_pr_comment(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    body: object = None,
) -> dict[str, Any]:
    """Post a non-empty Markdown comment to the selected tracked PR."""
    body = _comment_body(body)
    facet, reference = _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.comment_posting,
        unselected="Select a pull request to post a comment",
        unsupported="Posting comments on {kind} is not supported",
    )
    return facet.create_comment(root, reference, body=body)


def _details_target(
    session_id: str | None, pr_url: str | None
) -> tuple[PullRequestFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must support details editing."""
    return _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.details_editing,
        unselected="Select a pull request to edit its title or description",
        unsupported="Editing {kind} titles and descriptions is not supported",
    )


@_invalidates_panel_reads
def update_pr_details(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    title: object = None,
    body: object = None,
) -> dict[str, Any]:
    """Replace the selected PR's title and/or description.

    :param title: The new title, or ``None`` to keep it; surrounding space is dropped.
    :param body: The new description in markdown, or ``None`` to keep it.
    :returns: A ``session.github.pr_details`` with the PR's resulting title and body.
    :raises ValueError: On a blank or oversized title, an oversized body, neither
        field set, without a selected tracked PR, or when the provider refuses.
    """
    if title is not None and not isinstance(title, str):
        raise ValueError("Expected title to be a string")
    if body is not None and not isinstance(body, str):
        raise ValueError("Expected body to be a string")
    if title is None and body is None:
        raise ValueError("Expected a title or body to update")
    if title is not None:
        title = title.strip()
        if not title:
            raise ValueError("A pull request title cannot be empty")
        if len(title) > _MAX_TITLE_CHARS:
            raise ValueError(f"A pull request title can be at most {_MAX_TITLE_CHARS} characters")
    if body is not None and len(body) > _MAX_BODY_CHARS:
        raise ValueError(f"A pull request description can be at most {_MAX_BODY_CHARS} characters")
    facet, reference = _details_target(session_id, pr_url)
    return facet.edit_details(root, reference, title=title, body=body)


def _attachment_media_type(content: bytes) -> tuple[str, str] | None:
    """Return the ``(content_type, extension)`` the bytes start with, or ``None``."""
    for offset, signature, content_type, extension in _ATTACHMENT_SIGNATURES:
        if content[offset : offset + len(signature)] == signature:
            return content_type, extension
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp", "webp"
    if content[4:8] == b"ftyp":
        if content[8:12] == _QUICKTIME_BRAND:
            return "video/quicktime", "mov"
        if content[8:12] in _MP4_BRANDS:
            return "video/mp4", "mp4"
    return None


def _attachment_name(name: object, extension: str) -> str:
    """A file name for the upload, ending in ``extension`` as GitHub requires."""
    stem = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] if isinstance(name, str) else ""
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    stem = re.sub(r"[^\w.-]+", "-", stem).strip("-.")[:100] or "attachment"
    return f"{stem}.{extension}"


@_invalidates_panel_reads
def upload_pr_attachment(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    name: object = None,
    content: bytes = b"",
) -> dict[str, Any]:
    """Upload an image or video to embed in the selected PR's description.

    The media type comes from the content, not the client, since GitHub stores
    whatever type it is told.

    :param name: The file's name; its extension is replaced to match the content.
    :returns: A ``session.github.pr_attachment`` with the ``url`` to embed.
    :raises ValueError: On an empty, unsupported, or oversized file, without a
        selected tracked PR, or when the provider refuses the upload.
    """
    if not content:
        raise ValueError("The attachment is empty")
    media = _attachment_media_type(content)
    if media is None:
        raise ValueError("Attach a PNG, JPEG, GIF, or WebP image, or an MP4, MOV, or WebM video")
    content_type, extension = media
    limit = (
        MAX_VIDEO_ATTACHMENT_BYTES
        if content_type.startswith("video/")
        else _MAX_IMAGE_ATTACHMENT_BYTES
    )
    if len(content) > limit:
        kind = "A video" if content_type.startswith("video/") else "An image"
        raise ValueError(f"{kind} can be at most {limit // (1024 * 1024)} MB")
    facet, reference = _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.attachment_uploads,
        unselected="Select a pull request to attach files to",
        unsupported="Attaching files to a {kind} is not supported",
    )
    return facet.upload_attachment(
        root,
        reference,
        name=_attachment_name(name, extension),
        content_type=content_type,
        content=content,
    )


def _full_revision(head_sha: str | None, base_sha: str | None) -> tuple[str, str]:
    """Return both SHAs of a pinned read, rejecting a partial or malformed pair."""
    if (
        not head_sha
        or not base_sha
        or not _COMMIT_SHA.fullmatch(head_sha)
        or not _COMMIT_SHA.fullmatch(base_sha)
    ):
        raise ValueError("Expected full head and base commit SHAs")
    return head_sha, base_sha


def pr_changed_files(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """List the selected PR's changed files; empty when no provider serves it.

    With ``head_sha``/``base_sha``, a provider with :class:`PinnedRevisionFacet` lists
    that revision, echoing it only when verified; other providers list the current revision.
    """
    reference = _default_pr(session_id, pr_url)
    facet = _serving_facet(root, reference)
    if facet is None:
        return {"object": "list", "data": [], "has_more": False}
    if reference and (head_sha or base_sha) and isinstance(facet, PinnedRevisionFacet):
        head, base = _full_revision(head_sha, base_sha)
        return facet.pinned_changed_files(root, reference, head_sha=head, base_sha=base)
    return facet.changed_files(root, reference)


def pr_diff(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Return the selected PR as one unified diff; empty when no provider serves it."""
    reference = _default_pr(session_id, pr_url)
    facet = _serving_facet(root, reference)
    if facet is None:
        return {"object": PR_DIFF_OBJECT, "patch": ""}
    if reference and (head_sha or base_sha) and isinstance(facet, PinnedRevisionFacet):
        head, base = _full_revision(head_sha, base_sha)
        return facet.pinned_diff(root, reference, head_sha=head, base_sha=base)
    return facet.pr_diff(root, reference)


def _commits_target(
    session_id: str | None, pr_url: str | None
) -> tuple[CommitsFacet, SessionPullRequest]:
    """Return the selected tracked PR and its facet, which must list commits."""
    facet, reference = _capable_target(
        session_id,
        pr_url,
        capable=lambda capabilities: capabilities.commit_history,
        unselected="Select a pull request to list its commits",
        unsupported="Listing commits is not supported for {kind}",
    )
    if not isinstance(facet, CommitsFacet):
        raise ValueError("This provider does not list pull request commits")
    return facet, reference


def _commit_sha(value: object, field: str) -> str:
    """Return a full commit id, since an abbreviation can later name a different commit."""
    if not isinstance(value, str) or not _COMMIT_SHA.fullmatch(value):
        raise ValueError(f"Expected {field} to be a full commit SHA")
    return value


def pr_commits(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    head_sha: object = None,
) -> dict[str, Any]:
    """List the selected PR's commits, oldest first, at the displayed head.

    :raises ValueError: Without a selected tracked PR, when its provider cannot list
        commits, or when ``head_sha`` is not a full commit id.
    """
    facet, reference = _commits_target(session_id, pr_url)
    return facet.commits(root, reference, head_sha=_commit_sha(head_sha, "head_sha"))


def pr_commit_diff(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    commit_sha: object = None,
) -> dict[str, Any]:
    """Return one commit of the selected PR as a unified diff.

    :raises ValueError: Without a selected tracked PR, when its provider cannot list
        commits, or when ``commit_sha`` is not a full commit id.
    """
    facet, reference = _commits_target(session_id, pr_url)
    return facet.commit_diff(root, reference, commit_sha=_commit_sha(commit_sha, "commit_sha"))


def pr_compare_diff(
    root: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    head_sha: object = None,
    from_sha: object = None,
) -> dict[str, Any]:
    """Return the selected PR's changes after one of its commits, up to its head.

    :raises ValueError: Without a selected tracked PR, when its provider cannot list
        commits, or when either commit is not a full commit id.
    """
    facet, reference = _commits_target(session_id, pr_url)
    if not isinstance(facet, CommitCompareFacet):
        raise ValueError("This provider does not show changes since a commit")
    return facet.compare_diff(
        root,
        reference,
        head_sha=_commit_sha(head_sha, "head_sha"),
        from_sha=_commit_sha(from_sha, "from_sha"),
    )


def pr_file_diff(
    root: str,
    base: str,
    path: str,
    *,
    session_id: str | None = None,
    pr_url: str | None = None,
    previous_path: str | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Return one file's before and after content for the selected PR.

    :param base: Base branch for a workspace without a tracked PR; empty uses
        the branch PR's base.
    :raises ValueError: When no provider serves the workspace.
    """
    reference = _default_pr(session_id, pr_url)
    facet = _serving_facet(root, reference)
    if facet is None:
        raise ValueError("No supported git provider serves this workspace")
    return facet.file_diff(
        root,
        reference,
        path,
        base=base,
        previous_path=previous_path,
        head_sha=head_sha,
        base_sha=base_sha,
    )
