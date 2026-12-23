"""Reuse a pull request's last read while GitHub's conditional REST answers say it's unchanged.

With ``github_etag_reads`` on, the info read first asks GitHub's REST API, with each URL's
last ``ETag`` in ``If-None-Match``, whether the PR's issue, its head commit's check runs and
its combined status changed. GitHub doesn't count a ``304 Not Modified`` against the rate
limit, and GraphQL has no such answer, so when all of them are unchanged the last read stands
in for ``gh pr view``. ETags are per token, so every kept read is one account's.
"""

from __future__ import annotations

import copy
import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

# A kept read stands in for at most this long, so what no probe sees (the merge state after
# the base branch moves, auto-merge, review requests) is at most this old.
REUSE_SECONDS = 120.0
_KEPT_LIMIT = 256
# More check runs than this many pages aren't probed; such a PR always reads.
_MAX_CHECK_RUN_PAGES = 5
_CHECK_RUNS_PER_PAGE = 100

ProbeStatus = Literal["unchanged", "changed", "failed"]


@dataclass(frozen=True)
class ProbeAnswer:
    """What one conditional request said.

    :ivar status: ``unchanged`` for a 304, ``changed`` for a 200 that carried an ETag, and
        ``failed`` for anything else, which never lets a kept read stand in.
    :ivar etag: The ETag GitHub sent, when it sent one.
    :ivar total_count: The ``.total_count`` a 200 answered with, for a list, or ``None``.
    """

    status: ProbeStatus
    etag: str | None = None
    total_count: int | None = None


# Asks GitHub about one endpoint with an ETag (or none), as the read's account.
Probe = Callable[[str, "str | None"], ProbeAnswer]


@dataclass
class _Kept:
    data: dict[str, Any]
    read_at: float
    head_sha: str | None
    check_run_pages: int | None
    checks: bool
    etags: dict[str, str] = field(default_factory=dict)
    # Its head has more check runs than are probed, so nothing about it is probed or reused
    # until another head is read: probing would pay for a request on every poll.
    too_many_check_runs: bool = False


_clock = time.monotonic
_lock = threading.Lock()
# By (PR url, the account token's digest), and the kind of read for any but the info read.
_kept: OrderedDict[tuple[str, ...], _Kept] = OrderedDict()
# Bumped by every change the host makes and by the flag turning off, so a read that overlapped
# one is never kept.
_generation = 0

_ON: ContextVar[bool] = ContextVar("github_etag_reads", default=False)
# A full commit SHA (SHA-1 or SHA-256), the only head that goes into a probe's path.
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# RFC 9110's entity-tag: an optional weak prefix, then visible ASCII but '"' between quotes.
ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]*"')
MAX_ETAG_LENGTH = 512


def valid_entity_tag(etag: str) -> bool:
    """Whether ``etag`` may go back to GitHub in an ``If-None-Match`` header."""
    return len(etag) <= MAX_ETAG_LENGTH and ENTITY_TAG.fullmatch(etag) is not None


def _stamp(stamp: object) -> bool | None:
    """``True`` or ``False`` for a stamp that says so, ``None`` for a missing or unknown one."""
    if isinstance(stamp, str):
        stamp = {"true": True, "1": True, "false": False, "0": False}.get(stamp.strip().lower())
    return stamp if isinstance(stamp, bool) else None


@contextmanager
def scope(stamp: object) -> Iterator[None]:
    """Read GitHub in the block as the server's ``github_etag_reads`` stamp says.

    :param stamp: The request's ``github_etag_reads`` value. Only ``True`` (``"true"`` or
        ``"1"`` in a query string) turns it on. An explicit off (``False``, ``"false"`` or
        ``"0"``), which the server stamps on every GitHub request while the flag is off,
        forgets every kept read. A missing stamp, as on a host's file reads or from an
        older server, is off for the block and forgets nothing.
    """
    stamped = _stamp(stamp)
    if stamped is False:
        forget_all()
    token = _ON.set(stamped is True)
    try:
        yield
    finally:
        _ON.reset(token)


def enabled() -> bool:
    """Whether the running request's server stamped ``github_etag_reads`` on."""
    return _ON.get()


def forget_all() -> None:
    """Drop every kept read, and keep none from a read already running."""
    global _generation
    with _lock:
        _generation += 1
        _kept.clear()


@contextmanager
def forgetting_after() -> Iterator[None]:
    """Run a change to GitHub, then drop every kept read, whether or not GitHub confirmed it.

    A read that overlapped the change isn't kept either. Probes don't see every change the
    host can make (auto-merge, review requests), so no kept read may outlive one.
    """
    try:
        yield
    finally:
        forget_all()


def forget(pr_url: str) -> None:
    """Drop every account's kept read of ``pr_url``, and keep none from a read running now."""
    global _generation
    with _lock:
        _generation += 1
        for key in [key for key in _kept if key[0] == pr_url]:
            del _kept[key]


def generation() -> int:
    """The current generation, to pass to :func:`keep` for a read that starts now."""
    with _lock:
        return _generation


def _endpoints(repository: str, number: int, kept: _Kept | None) -> list[str]:
    """The REST URLs whose ETags stand for the PR's state; checks only once its head is known."""
    endpoints = [f"repos/{repository}/issues/{number}"]
    if kept is None or kept.head_sha is None or not kept.checks:
        return endpoints
    commit = f"repos/{repository}/commits/{kept.head_sha}"
    pages = kept.check_run_pages or 1
    endpoints += [
        f"{commit}/check-runs?per_page={_CHECK_RUNS_PER_PAGE}&page={page}"
        for page in range(1, pages + 1)
    ]
    endpoints.append(f"{commit}/status?per_page=100")
    return endpoints


@dataclass
class Pass:
    """One read's probes: whether the kept read stands in, and the ETags to keep after a read.

    :ivar data: A copy of the kept read when every probe answered unchanged within
        :data:`REUSE_SECONDS`, else ``None`` and the caller reads.
    """

    key: tuple[str, ...]
    generation: int
    data: dict[str, Any] | None
    etags: dict[str, str]
    check_run_pages: int | None
    # ``False`` when nothing was probed, for a head with too many check runs.
    probed: bool = True


def probe(
    key: tuple[str, ...],
    repository: str,
    number: int,
    ask: Probe,
    run_all: Callable[[list[Callable[[], ProbeAnswer]]], list[ProbeAnswer]],
    *,
    endpoints: list[str] | None = None,
    reuse_seconds: float = REUSE_SECONDS,
) -> Pass:
    """Ask GitHub whether the PR changed since the read kept for *key*.

    Every probe runs, even when one already changed, so the ETags kept with the next read
    describe GitHub's state from before it. A URL with no kept ETag counts as changed.

    :param key: ``(PR url, account token digest)``.
    :param ask: Sends one conditional request as the key's account.
    :param run_all: Runs the probes, e.g. concurrently, returning their answers in order.
    :param endpoints: The URLs to probe, for a read other than the info read; by default the
        PR's issue and its head's checks.
    :param reuse_seconds: How old a kept read may be and still stand in.
    """
    with _lock:
        current = _generation
        kept = _kept.get(key)
        kept_etags = dict(kept.etags) if kept else {}
    if kept is not None and kept.too_many_check_runs:
        return Pass(key, current, None, {}, None, probed=False)
    if endpoints is None:
        endpoints = _endpoints(repository, number, kept)
    answers = run_all(
        [
            (lambda endpoint=endpoint: ask(endpoint, kept_etags.get(endpoint)))
            for endpoint in endpoints
        ]
    )
    etags: dict[str, str] = {}
    unchanged = kept is not None
    pages = kept.check_run_pages if kept else None
    for endpoint, answer in zip(endpoints, answers, strict=True):
        if answer.status != "unchanged" or endpoint not in kept_etags:
            unchanged = False
        # A 304 matched the ETag sent, which GitHub needn't echo; a failed probe keeps its old
        # one, which describes a state no newer than the read.
        etag = answer.etag if answer.status == "changed" else kept_etags.get(endpoint)
        if etag:
            etags[endpoint] = etag
        if (
            answer.status == "changed"
            and "/check-runs?" in endpoint
            and endpoint.endswith("&page=1")
        ):
            pages = _pages(answer.total_count)
    fresh = kept is not None and _clock() - kept.read_at < reuse_seconds
    data = copy.deepcopy(kept.data) if unchanged and fresh and kept is not None else None
    return Pass(key, current, data, etags, pages)


def _pages(total_count: int | None) -> int | None:
    if total_count is None:
        return None
    return max(1, math.ceil(total_count / _CHECK_RUNS_PER_PAGE))


def keep(
    read: Pass,
    data: dict[str, Any],
    head_sha: object,
    *,
    reusable: bool = True,
    checks: bool = True,
) -> None:
    """Keep a read the caller just made, with the ETags its probes got before it.

    Nothing is kept when the host changed the PR since the probes began. A head with too many
    check runs to probe is marked, so it isn't probed again until another head is read. A head
    that moved drops the old head's check ETags.

    :param head_sha: The read's head commit; anything but a full SHA keeps nothing.
    :param reusable: ``False`` for a read that mustn't stand in for later ones; it also drops
        the read kept before it, which is older.
    :param checks: Whether the read holds the head's checks; only then are they probed.
    """
    sha = head_sha if isinstance(head_sha, str) and COMMIT_SHA.fullmatch(head_sha) else None
    with _lock:
        if read.generation != _generation:
            return
        if sha is None or not reusable:
            _kept.pop(read.key, None)
            return
        previous = _kept.get(read.key)
        if not read.probed and previous is not None and previous.head_sha == sha:
            # Still the head with too many check runs: it stays unprobed, and recently used.
            _kept.move_to_end(read.key)
            return
        etags = dict(read.etags)
        pages = read.check_run_pages
        if previous is None or previous.head_sha != sha or not checks or not previous.checks:
            # Check probes for another head, or from before the read held checks, say
            # nothing about this one.
            etags = {
                endpoint: etag for endpoint, etag in etags.items() if "/commits/" not in endpoint
            }
            pages = None
        if pages is not None and pages > _MAX_CHECK_RUN_PAGES:
            _kept[read.key] = _Kept({}, _clock(), sha, pages, checks, too_many_check_runs=True)
        else:
            _kept[read.key] = _Kept(copy.deepcopy(data), _clock(), sha, pages, checks, etags)
        _kept.move_to_end(read.key)
        while len(_kept) > _KEPT_LIMIT:
            _kept.popitem(last=False)
