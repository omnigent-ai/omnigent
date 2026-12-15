"""With github_etag_reads on, an unchanged PR's info read comes from its last read, as GitHub's
conditional REST answers say; gh is faked at the process boundary so the real ``_gh`` runs."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import pytest

from omnigent.runner import github_etag_reads, github_resource, pr_resource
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

    def change(self, endpoint: str) -> None:
        self.etags[endpoint] = f'W/"{endpoint}-{len(self.calls)}"'

    def etag(self, endpoint: str) -> str:
        return self.etags.setdefault(endpoint, f'"{endpoint}-0"')

    def run(
        self, argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        del cwd, timeout
        self.calls.append((argv, env))
        if argv[1:3] == ["pr", "view"]:
            self.pr_reads += 1
            pr = {"number": 7, "url": _URL, "title": self.title, "headRefOid": self.head}
            return 0, json.dumps({**pr, "read": self.pr_reads}), ""
        if argv[1:3] == ["auth", "token"]:
            return 0, "active-token\n", ""
        assert argv[1] == "api" and "--include" in argv, argv
        endpoint = next(word for word in argv[2:] if word.startswith("repos/"))
        if endpoint in self.failures:
            return self.failures[endpoint]
        etag = self.etag(endpoint)
        sent = [argv[i + 1] for i, word in enumerate(argv) if word == "-H"]
        if f"If-None-Match: {etag}" in sent:
            echoed = f"Etag: {etag}\r\n" if self.echo_etags else ""
            return 1, f"HTTP/1.1 304 Not Modified\r\n{echoed}\r\n", "gh: HTTP 304"
        total = f"{self.check_runs}\n" if "/check-runs?" in endpoint else ""
        return 0, f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\nX-Ratelimit-Used: 1\r\n\r\n{total}", ""

    def probes(self) -> list[str]:
        return [
            next(word for word in argv if word.startswith("repos/"))
            for argv, _ in self.calls
            if argv[1] == "api"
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


@pytest.mark.parametrize("changed", ["issue", "checks", "status"])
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


def test_off_sends_no_probe_and_forgets_every_kept_read(github: FakeGitHub) -> None:
    _warm(github)
    for stamp in (False, None, "false", "0"):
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
    assert [_read()["read"] for _ in range(3)] == [4, 5, 6]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((1, 'HTTP/1.1 304 Not Modified\r\nETag: "abc"\r\n\r\n', ""), ("unchanged", '"abc"')),
        ((0, 'HTTP/2.0 200 OK\r\netag: W/"abc"\r\n\r\n12\n', ""), ("changed", 'W/"abc"')),
        # Only a well-formed entity tag is ever sent back in a header.
        ((0, 'HTTP/2.0 200 OK\r\nEtag: "a"b"\r\n\r\n', ""), ("failed", None)),
        ((0, "HTTP/2.0 200 OK\r\nEtag: abc\r\n\r\n", ""), ("failed", None)),
        ((1, "", "unexpected end of JSON input"), ("failed", None)),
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
