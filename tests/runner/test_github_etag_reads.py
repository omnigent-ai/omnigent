"""With github_etag_reads on, an unchanged PR's info read comes from its last read, as GitHub's
conditional REST answers say; gh is faked at the process boundary so the real ``_gh`` runs."""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import pytest

from omnigent.runner import (
    github_etag_reads,
    github_resource,
    github_review_threads,
    pr_resource,
)
from omnigent.runner.session_prs import PullRequestRef

_URL = "https://github.com/example/app/pull/7"
_REFERENCE = PullRequestRef.from_url(_URL)
_FIELDS = "number,url,title,headRefOid,updatedAt"
_ISSUE = "repos/example/app/issues/7"


def _checks(sha: str, page: int = 1) -> str:
    return f"repos/example/app/commits/{sha}/check-runs?per_page=100&page={page}"


def _status(sha: str) -> str:
    return f"repos/example/app/commits/{sha}/status?per_page=100"


@dataclass
class FakeGitHub:
    """GitHub as ``gh`` answers it: each REST URL's ETag, and the PR that ``gh pr view`` reads."""

    head: str = "a" * 40
    title: str = "First"
    check_runs: int = 3
    etags: dict[str, str] = field(default_factory=dict)
    # Endpoints that answer with this ``gh`` result instead, e.g. a rate limit.
    failures: dict[str, tuple[int | None, str, str]] = field(default_factory=dict)
    calls: list[tuple[list[str], dict[str, str] | None]] = field(default_factory=list)
    pr_reads: int = 0
    echo_etags: bool = True
    merge_state: str = "CLEAN"
    state: str = "OPEN"
    # Whether the token may read checks; gh drops ``statusCheckRollup`` when it may not.
    checks_readable: bool = True
    # The timeout each REST probe ran with.
    probe_timeouts: list[float] = field(default_factory=list)
    thread_reads: int = 0
    base: str = "b" * 40
    # Whether GitHub answers the review-thread query with errors beside its data.
    thread_errors: bool = False

    def change(self, endpoint: str) -> None:
        self.etags[endpoint] = f'W/"{endpoint}-{len(self.calls)}"'

    def etag(self, endpoint: str) -> str:
        return self.etags.setdefault(endpoint, f'"{endpoint}-0"')

    def run(
        self, argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        del cwd
        self.calls.append((argv, env))
        if argv[1:3] == ["pr", "view"]:
            self.pr_reads += 1
            pr = {"number": 7, "url": _URL, "title": self.title, "headRefOid": self.head}
            pr["mergeStateStatus"] = self.merge_state
            pr["state"] = self.state
            if self.checks_readable:
                pr["statusCheckRollup"] = []
            return 0, json.dumps({**pr, "read": self.pr_reads}), ""
        if argv[1:3] == ["auth", "token"]:
            return 0, "active-token\n", ""
        if argv[1] == "api" and "graphql" in argv:
            with open(argv[argv.index("--input") + 1], encoding="utf-8") as payload:
                assert "reviewThreads" in json.load(payload)["query"]
            self.thread_reads += 1
            thread = {"id": f"PRRT_{self.thread_reads}", "comments": {"nodes": [{"id": "C_1"}]}}
            pr = {
                "headRefOid": self.head,
                "baseRefOid": self.base,
                "reviewThreads": {
                    "nodes": [thread],
                    "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                },
            }
            answer: dict[str, Any] = {"data": {"repository": {"pullRequest": pr}}}
            if self.thread_errors:
                answer["errors"] = [{"message": "Something went wrong"}]
            return 0, json.dumps(answer), ""
        assert argv[1] == "api" and "--include" in argv, argv
        self.probe_timeouts.append(timeout)
        endpoint = next(word for word in argv[2:] if word.startswith("repos/"))
        if endpoint in self.failures:
            return self.failures[endpoint]
        etag = self.etag(endpoint)
        sent = [argv[i + 1] for i, word in enumerate(argv) if word == "-H"]
        if f"If-None-Match: {etag}" in sent:
            echoed = f"Etag: {etag}\r\n" if self.echo_etags else ""
            return 1, f"HTTP/1.1 304 Not Modified\r\n{echoed}\r\n", "gh: HTTP 304"
        jq = argv[argv.index("--jq") + 1]
        if "/comments?" in endpoint and not jq.startswith("if type"):
            # gh's jq on a list answer: ``.total_count`` fails, so gh exits 1 after the 200.
            return (
                1,
                f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\n\r\n",
                "expected an object but got: array",
            )
        total = f"{self.check_runs}\n" if "/check-runs?" in endpoint else ""
        return 0, f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\nX-Ratelimit-Used: 1\r\n\r\n{total}", ""

    def probes(self) -> list[str]:
        return [
            next(word for word in argv if word.startswith("repos/"))
            for argv, _ in self.calls
            if argv[1] == "api" and "--include" in argv
        ]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(github_resource, "_run", fake.run)
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _repo: None)
    monkeypatch.setattr(github_etag_reads, "_clock", lambda: _NOW[0])
    _NOW[0] = 0.0
    github_etag_reads.forget_all()
    return fake


_NOW = [0.0]


def _read(etag_reads: object = True) -> dict[str, Any] | None:
    with pr_resource.github_read_budget_scope(None, etag_reads):
        data, outcome = github_resource._pr_json_unless_unchanged("/root", _REFERENCE, _FIELDS)
    assert outcome == github_resource._PR_ANSWERED
    return data


def _warm(github: FakeGitHub) -> None:
    """Two reads: the first learns the head, the second the check ETags for it."""
    assert _read()["read"] == 1
    assert _read()["read"] == 2
    # With no account chosen, the read runs as the account its probes asked as.
    reads = [env for argv, env in github.calls if argv[1:3] == ["pr", "view"]]
    assert [env["GH_TOKEN"] if env else None for env in reads] == ["active-token"] * 2


def test_an_unchanged_pr_reuses_its_read_until_the_backstop(github: FakeGitHub) -> None:
    _warm(github)
    github.calls.clear()

    assert _read()["read"] == 2
    assert github.pr_reads == 2
    # Each probe carried the ETag GitHub gave for that URL, and nothing else was new.
    head = github.head
    assert sorted(github.probes()) == sorted([_ISSUE, _checks(head), _status(head)])
    for argv, env in github.calls:
        if argv[1] == "api":
            sent = [argv[i + 1] for i, word in enumerate(argv) if word == "-H"]
            endpoint = next(word for word in argv if word.startswith("repos/"))
            assert sent == [f"If-None-Match: {github.etag(endpoint)}"]
            assert env is not None and env["GH_TOKEN"] == "active-token"

    # Past the backstop a 304 no longer stands in: what no probe sees is at most 120 s old.
    _NOW[0] += github_etag_reads.REUSE_SECONDS
    assert _read()["read"] == 3
    assert _read()["read"] == 3


def test_a_reused_read_is_a_copy(github: FakeGitHub) -> None:
    _warm(github)
    _read()["title"] = "Changed by a caller"
    assert _read()["title"] == "First"


def test_a_probe_gives_up_soon_and_none_run_near_the_reads_deadline(github: FakeGitHub) -> None:
    _warm(github)
    assert github.probe_timeouts
    assert max(github.probe_timeouts) <= github_resource._PROBE_TIMEOUT_SECONDS
    github.probe_timeouts.clear()

    # Too little of the deadline is left to spend any on a probe: the read gets all of it.
    with github_resource._gh_deadline_scope(time.monotonic() + 4):
        assert _read()["read"] == 3
    assert github.probe_timeouts == []


def test_a_read_whose_merge_state_is_still_unknown_isnt_reused(github: FakeGitHub) -> None:
    _warm(github)
    github.merge_state = "UNKNOWN"
    _NOW[0] += github_etag_reads.REUSE_SECONDS

    # GitHub is still working mergeability out: each poll reads until it has.
    assert [_read()["read"] for _ in range(3)] == [3, 4, 5]
    assert not github_etag_reads._kept
    github.merge_state = "BEHIND"
    assert [_read()["read"] for _ in range(3)] == [6, 7, 7]


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_pr_no_longer_open_is_reused_though_its_merge_state_is_unknown(
    github: FakeGitHub, state: str
) -> None:
    # GitHub reports no mergeability for a merged or closed PR; there's nothing left to settle.
    github.merge_state, github.state = "UNKNOWN", state

    assert [_read()["read"] for _ in range(4)] == [1, 2, 2, 2]


def test_a_head_that_isnt_a_commit_sha_is_never_probed(github: FakeGitHub) -> None:
    github.head = "x/../../user"

    assert [_read()["read"] for _ in range(3)] == [1, 2, 3]
    assert github.probes() == [_ISSUE] * 3
    assert not github_etag_reads._kept


def test_kept_reads_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_etag_reads, "_KEPT_LIMIT", 2)
    github_etag_reads.forget_all()
    for number in (1, 2, 3):
        read = github_etag_reads.Pass(
            (f"{_URL}{number}", ""), github_etag_reads.generation(), None, {}, None
        )
        github_etag_reads.keep(read, {"number": number}, "a" * 40)
    assert [key[0] for key in github_etag_reads._kept] == [f"{_URL}2", f"{_URL}3"]


@pytest.mark.parametrize("changed", ["issue", "checks"])
def test_any_changed_probe_reads_again(github: FakeGitHub, changed: str) -> None:
    _warm(github)
    github.title = "Renamed"
    github.change(
        {"issue": _ISSUE, "checks": _checks(github.head), "status": _status(github.head)}[changed]
    )

    data = _read()
    assert (data["read"], data["title"]) == (3, "Renamed")
    # The read is kept with the ETags its probes got before it.
    assert _read()["read"] == 3


def test_a_push_moves_the_check_probes_to_the_new_head(github: FakeGitHub) -> None:
    _warm(github)
    old = github.head
    github.head = "b" * 40
    github.change(_ISSUE)

    assert _read()["read"] == 3
    github.calls.clear()
    # The old head's check ETags say nothing about the new head, so it reads once more.
    assert _read()["read"] == 4
    assert _checks(github.head) in github.probes() and _checks(old) not in github.probes()
    assert _read()["read"] == 4


@pytest.mark.parametrize(
    "failure",
    [
        (1, "", "gh: API rate limit exceeded for user ID 1. (HTTP 403)"),
        (1, "HTTP/2.0 429 Too Many Requests\r\n\r\n", "gh: HTTP 429"),
        (1, "HTTP/2.0 502 Bad Gateway\r\n\r\n", "gh: HTTP 502"),
        (None, "", "timed out"),
        (0, "HTTP/2.0 200 OK\r\n\r\n", ""),  # no ETag to keep
    ],
)
def test_a_failed_probe_reads_as_before(
    github: FakeGitHub, failure: tuple[int | None, str, str]
) -> None:
    _warm(github)
    github.failures[_status(github.head)] = failure

    assert _read()["read"] == 3
    assert _read()["read"] == 4
    # Once the probe answers again, its old ETag still describes a state before the reads.
    del github.failures[_status(github.head)]
    assert _read()["read"] == 4


def test_a_rate_limited_probe_is_not_the_reads_answer(github: FakeGitHub) -> None:
    _warm(github)
    github.failures[_ISSUE] = (1, "", "gh: API rate limit exceeded for user ID 1. (HTTP 403)")

    with github_resource.watch_rate_limit() as watch:
        assert _read()["read"] == 3
    # The read itself was answered, and it is the block's last call.
    assert watch.limit is None


def test_an_unstamped_request_is_off_but_forgets_nothing(github: FakeGitHub) -> None:
    _warm(github)
    # A host's file reads and an older server's requests carry no stamp.
    with pr_resource.github_read_budget_scope(None, None):
        assert not github_etag_reads.enabled()
    with github_resource._gh_call_count_scope() as count:
        assert _read(None)["read"] == 3
    assert Counter(command for command, _ in count.by_command.elements()) == {"pr view": 1}
    # The read kept from before still stands in for the next stamped request.
    assert _read()["read"] == 2


def test_off_sends_no_probe_and_forgets_every_kept_read(github: FakeGitHub) -> None:
    _warm(github)
    for stamp in (False, "false", "0"):
        github.calls.clear()
        with github_resource._gh_call_count_scope() as count:
            assert _read(stamp)["read"] > 2
        assert Counter(command for command, _ in count.by_command.elements()) == {"pr view": 1}
        # Turned off live: nothing is left to stand in once it turns back on.
        assert not github_etag_reads._kept
    # github_read_budget off turns it off too.
    with pr_resource.github_read_budget_scope(False, True):
        assert not github_etag_reads.enabled()
    with pr_resource.github_read_budget_scope("true", "true"):
        assert github_etag_reads.enabled()


def test_each_account_keeps_its_own_read(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _warm(github)
    chosen: dict[str, str] = {}
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _r: "other")
    monkeypatch.setattr(
        github_resource,
        "_gh_auth_token",
        lambda _root, login, _host: chosen.setdefault(login, "other-token"),
    )
    github.calls.clear()

    # Another account's ETags and comment rights are never this one's.
    assert _read()["read"] == 3
    tokens = {env["GH_TOKEN"] for _, env in github.calls if env is not None}
    assert tokens == {"other-token"}
    assert [key[1] for key in github_etag_reads._kept] == [
        github_resource.hashlib.sha256(token.encode()).hexdigest()
        for token in ("active-token", "other-token")
    ]


def test_no_probe_when_gh_cant_name_the_active_account(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_resource, "_gh_active_token", lambda _root, _host: None)

    assert _read()["read"] == 1
    assert _read()["read"] == 2
    assert github.probes() == [] and not github_etag_reads._kept


def test_the_hosts_own_change_reads_again(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _warm(github)
    github_resource.conversation_changed(_URL)
    assert _read()["read"] == 3
    _read()
    pr_resource.drop_panel_reads()
    assert _read()["read"] == 5

    # A change made while a read runs keeps that read from standing in for the next.
    run = github.run

    def changed_while_reading(argv: list[str], **kwargs: Any) -> tuple[int | None, str, str]:
        if argv[1:3] == ["pr", "view"]:
            github_resource.conversation_changed(_URL)
        return run(argv, **kwargs)

    monkeypatch.setattr(github_resource, "_run", changed_while_reading)
    assert _read()["read"] == 6
    assert not github_etag_reads._kept
    monkeypatch.setattr(github_resource, "_run", run)
    assert _read()["read"] == 7


def test_more_check_runs_than_it_probes_always_reads(github: FakeGitHub) -> None:
    github.check_runs = 250
    _warm(github)
    # Three pages now: the two new ones have no ETag yet.
    assert _read()["read"] == 3
    assert _read()["read"] == 3
    assert {_checks(github.head, page) for page in (1, 2, 3)} <= set(github.probes())

    github.check_runs = 501
    github.change(_checks(github.head))
    assert _read()["read"] == 4
    # Too many to probe for this head: each poll reads, and sends no REST request it pays for.
    github.calls.clear()
    assert [_read()["read"] for _ in range(3)] == [5, 6, 7]
    assert github.probes() == []
    # A push brings a head whose check runs may fit again: it's probed from then on.
    github.head = "c" * 40
    github.check_runs = 3
    assert [_read()["read"] for _ in range(3)] == [8, 9, 9]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((1, 'HTTP/1.1 304 Not Modified\r\nETag: "abc"\r\n\r\n', ""), ("unchanged", '"abc"')),
        ((0, 'HTTP/2.0 200 OK\r\netag: W/"abc"\r\n\r\n12\n', ""), ("changed", 'W/"abc"')),
        # Only a well-formed entity tag is ever sent back in a header.
        ((0, 'HTTP/2.0 200 OK\r\nEtag: "a"b"\r\n\r\n', ""), ("failed", None)),
        ((0, "HTTP/2.0 200 OK\r\nEtag: abc\r\n\r\n", ""), ("failed", None)),
        ((0, f'HTTP/2.0 200 OK\r\nEtag: "{"a" * 511}"\r\n\r\n', ""), ("failed", None)),
        (
            (0, f'HTTP/2.0 200 OK\r\nEtag: "{"a" * 510}"\r\n\r\n', ""),
            ("changed", f'"{"a" * 510}"'),
        ),
        ((0, 'HTTP/2.0 404 Not Found\r\nEtag: "abc"\r\n\r\n', ""), ("failed", None)),
    ],
)
def test_probe_answers(
    answer: tuple[int | None, str, str], expected: tuple[str, str | None]
) -> None:
    probed = github_resource._probe_answer(answer)
    assert (probed.status, probed.etag if probed.status != "failed" else None) == expected


def test_a_304_that_doesnt_echo_its_etag_still_stands_in(github: FakeGitHub) -> None:
    github.echo_etags = False
    _warm(github)

    assert [_read()["read"] for _ in range(3)] == [2, 2, 2]


def test_a_token_that_cant_read_checks_probes_only_the_issue(github: FakeGitHub) -> None:
    github.checks_readable = False

    # Its reads show no checks, so check probes could only cost calls.
    assert [_read()["read"] for _ in range(3)] == [1, 1, 1]
    assert github.probes() == [_ISSUE] * 3
    github.change(_ISSUE)
    assert _read()["read"] == 2
    # Allowed to read checks again: they're probed from the next read on.
    github.checks_readable = True
    github.change(_ISSUE)
    assert [_read()["read"] for _ in range(3)] == [3, 4, 4]
    assert _checks(github.head) in github.probes()


def test_all_probes_share_one_budget_and_run_at_once(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.check_runs = 500
    _warm(github)
    assert _read()["read"] == 3  # learns the other four check-run pages
    # Seven probes (issue, 5 pages, status): in waves, the first ones would wait here forever.
    together = threading.Barrier(7, timeout=5)
    run = github.run

    def at_once(argv: list[str], **kwargs: Any) -> tuple[int | None, str, str]:
        if argv[1] == "api":
            # Each ends by the shared budget's end, never 3 s after its own start.
            assert kwargs["timeout"] <= github_resource._PROBE_TIMEOUT_SECONDS
            together.wait()
        return run(argv, **kwargs)

    monkeypatch.setattr(github_resource, "_run", at_once)
    with github_resource._gh_deadline_scope(time.monotonic() + 30):
        assert _read()["read"] == 3
        # The read keeps its own deadline, and a probe's cut doesn't mark it timed out.
        assert github_resource._gh_deadline.get() is not None
        assert not github_resource._gh_timed_out.get()


def test_a_polled_head_with_too_many_check_runs_stays_recent(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.check_runs = 501
    _warm(github)
    assert github_etag_reads._kept[next(iter(github_etag_reads._kept))].too_many_check_runs
    monkeypatch.setattr(github_etag_reads, "_KEPT_LIMIT", 2)
    # Another PR's read is kept after the mark; polling the marked PR again makes it recent.
    other = github_etag_reads.Pass(("other", ""), github_etag_reads.generation(), None, {}, None)
    github_etag_reads.keep(other, {"number": 8}, "b" * 40)
    _read()
    third = github_etag_reads.Pass(("third", ""), github_etag_reads.generation(), None, {}, None)
    github_etag_reads.keep(third, {"number": 9}, "b" * 40)

    # The idle entry goes first, not the mark polled a moment ago.
    assert [key[0] for key in github_etag_reads._kept] == [_URL, "third"]


_COMMENTS = "repos/example/app/pulls/7/comments?per_page=100&sort=updated&direction=desc"


def _threads(etag_reads: object = True, **page: str) -> dict[str, Any]:
    with pr_resource.github_read_budget_scope(None, etag_reads):
        return github_review_threads.read_threads("/root", _REFERENCE, **page)


def _thread_read(page: dict[str, Any]) -> str:
    """Which GraphQL read the page came from, as its one thread's id names it."""
    return page["data"][0]["id"]


def test_an_unchanged_first_page_of_review_threads_is_reused_for_60_s(github: FakeGitHub) -> None:
    assert _thread_read(_threads()) == "PRRT_1"
    # With no account chosen, the read runs as the account its probes asked as, so the page
    # kept under that account's key holds that account's rights.
    reads = [env for argv, env in github.calls if "graphql" in argv]
    assert [env["GH_TOKEN"] if env else None for env in reads] == ["active-token"]
    github.calls.clear()
    assert _thread_read(_threads()) == "PRRT_1"
    assert github.thread_reads == 1
    # The probes run concurrently, so they're recorded in either order.
    assert Counter(github.probes()) == Counter([_ISSUE, _COMMENTS])
    # Each asked with the ETag GitHub gave that URL, as the read's account.
    for argv, env in github.calls:
        if "--include" not in argv:
            continue
        endpoint = next(word for word in argv if word.startswith("repos/"))
        assert [argv[i + 1] for i, word in enumerate(argv) if word == "-H"] == [
            f"If-None-Match: {github.etag(endpoint)}"
        ]
        assert env is not None and env["GH_TOKEN"] == "active-token"

    # A thread resolved by someone else moves no ETag, so a kept page is at most 60 s old.
    _NOW[0] += github_review_threads.REUSE_SECONDS
    assert _thread_read(_threads()) == "PRRT_2"
    assert _thread_read(_threads()) == "PRRT_2"


@pytest.mark.parametrize("changed", [_ISSUE, _COMMENTS], ids=["push-or-review", "comment"])
def test_a_changed_probe_reads_the_review_threads_again(github: FakeGitHub, changed: str) -> None:
    _threads()
    github.change(changed)

    assert _thread_read(_threads()) == "PRRT_2"
    assert _thread_read(_threads()) == "PRRT_2"


def test_review_threads_and_the_info_read_are_kept_apart(github: FakeGitHub) -> None:
    _warm(github)
    # The info read kept from before can't stand in for the threads, or the other way round.
    assert _thread_read(_threads()) == "PRRT_1"
    assert _read()["read"] == 2
    assert _thread_read(_threads()) == "PRRT_1"
    assert {key[2] for key in github_etag_reads._kept if len(key) == 3} == {"review_threads"}


def test_a_later_page_always_reads_and_a_moved_revision_reads_the_first_again(
    github: FakeGitHub,
) -> None:
    first = _threads()
    pinned = {"after": "next", "head_sha": first["head_sha"], "base_sha": first["base_sha"]}
    github.calls.clear()
    assert _thread_read(_threads(**pinned)) == "PRRT_2"
    assert github.probes() == []

    # The base moved, which no probe sees: the page asked for is refused, and the refresh
    # it asks for reads the first page again rather than the kept one.
    github.base = "c" * 40
    with pytest.raises(ValueError, match="refresh"):
        _threads(**pinned)
    assert _thread_read(_threads()) == "PRRT_4"


def test_a_partly_answered_first_page_isnt_kept(github: FakeGitHub) -> None:
    github.thread_errors = True
    assert [_thread_read(_threads()) for _ in range(3)] == ["PRRT_1", "PRRT_2", "PRRT_3"]
    github.thread_errors = False
    # A whole page is kept, with the ETags its probes got before it.
    assert [_thread_read(_threads()) for _ in range(3)] == ["PRRT_4", "PRRT_4", "PRRT_4"]


def test_a_rate_limited_review_comments_probe_reads_the_threads(github: FakeGitHub) -> None:
    # Other probe failures fall back the same way; see test_a_failed_probe_reads_as_before.
    _threads()
    github.failures[_COMMENTS] = (1, "", "gh: API rate limit exceeded for user ID 1. (HTTP 403)")
    # The read answers, though the probe didn't: the read's own rate-limit watch covers only it.
    assert _thread_read(_threads()) == "PRRT_2"
    del github.failures[_COMMENTS]
    # The ETag kept from before the failure still describes a state no newer than the read.
    assert _thread_read(_threads()) == "PRRT_2"


def test_review_threads_send_no_probe_with_the_flag_off(github: FakeGitHub) -> None:
    assert _thread_read(_threads()) == "PRRT_1"
    for stamp, fresh in ((False, "PRRT_2"), (None, "PRRT_3")):
        with github_resource._gh_call_count_scope() as count:
            # Off, or unstamped by an older server: each page is GitHub's answer now.
            assert _thread_read(_threads(stamp)) == fresh
        assert Counter(command for command, _ in count.by_command.elements()) == {"api graphql": 1}


def test_the_hosts_own_change_reads_the_review_threads_again(github: FakeGitHub) -> None:
    _threads()
    # e.g. a reply or a resolve through the host, which forgets every kept read when it ends.
    with github_etag_reads.forgetting_after():
        pass
    assert _thread_read(_threads()) == "PRRT_2"
