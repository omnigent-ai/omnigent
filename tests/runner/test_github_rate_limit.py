"""A ``gh`` answer that ran into a rate limit says so, and only with the flag on.

The read that failed reports its own answer's limit; a rate-limited sign-in check is no
answer, never a sign-out.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.runner import github_rate_limit, github_resource, pr_resource
from omnigent.runner.github_rate_limit import RateLimit
from omnigent.runner.pull_request_errors import RateLimitedError
from omnigent.runner.session_prs import PullRequestRef

_HOST = "ghe.example.com"
_PR = PullRequestRef.from_url(f"https://{_HOST}/example/app/pull/7")
_VIEW = ["pr", "view", "7", "-R", f"{_HOST}/example/app", "--json", "title"]
_REST_LIMIT = (1, "", "API rate limit exceeded for user ID 1. (HTTP 403)")
_GRAPHQL_LIMIT = (
    1,
    json.dumps({"data": None, "errors": [{"type": "RATE_LIMITED", "message": "limit"}]}),
    "GraphQL: API rate limit already exceeded for user ID 1.",
)
_UNAUTHORIZED = (1, "", "HTTP 401: Bad credentials")


@pytest.mark.parametrize(
    ("answer", "limit"),
    [
        (_REST_LIMIT, RateLimit("primary")),
        (_GRAPHQL_LIMIT, RateLimit("primary")),
        ((0, _GRAPHQL_LIMIT[1], ""), RateLimit("primary")),
        ((1, "", "You have exceeded a secondary rate limit."), RateLimit("secondary")),
        ((1, "", "HTTP 429: Too Many Requests"), RateLimit("secondary")),
        (
            (75, "", "[command_timer] Rate limit reached for gh auth; retry in 1sec."),
            RateLimit("local", 1.0),
        ),
        ((75, "", "Rate limit reached; retry in 2 min"), RateLimit("local", 120.0)),
        ((75, "", ""), None),
        ((1, "", "HTTP 401: Bad credentials"), None),
        ((1, "", "The client certificate is missing or expired"), None),
        ((0, '{"data": {}}', ""), None),
        ((None, "", "timed out"), None),
    ],
)
def test_classify_names_only_a_rate_limit(
    answer: tuple[int | None, str, str], limit: RateLimit | None
) -> None:
    assert github_rate_limit.classify(*answer) == limit


def test_the_page_is_told_when_reads_resume_only_when_the_answer_said() -> None:
    stated = RateLimit("local", 1.0).payload(_HOST, 1_000.4)
    assert stated == {"kind": "local", "host": _HOST, "until": 1_002}
    assert RateLimit("primary").payload(_HOST, 1_000.4) == {"kind": "primary", "host": _HOST}
    assert RateLimit("secondary").payload(None, 1_000.0) == {"kind": "secondary"}


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[int | None, str, str]]]:
    """``gh``'s next answers, in turn; each start is counted by :func:`_gh_call_count_scope`."""
    queued: list[tuple[int | None, str, str]] = []
    monkeypatch.setattr(
        github_resource, "_run", lambda _argv, **_: queued.pop(0) if queued else (0, "{}", "")
    )
    yield queued


def _gh(argv: list[str]) -> tuple[int | None, str, str]:
    return github_resource._gh(argv, cwd="/root")


def test_a_call_hears_only_its_own_answers_limit_and_every_call_still_runs(
    answers: list[tuple[int | None, str, str]],
) -> None:
    answers.extend([_REST_LIMIT, (0, "{}", ""), _REST_LIMIT, _REST_LIMIT])
    with github_resource._gh_call_count_scope() as calls:
        with github_resource.watch_rate_limit() as watch:
            assert _gh(_VIEW) == _REST_LIMIT
        assert watch.limit is not None
        assert (watch.limit.host, watch.limit.limit) == (_HOST, RateLimit("primary"))
        # A block hears its last call: answered then limited is limited, and the reverse isn't.
        with github_resource.watch_rate_limit() as watch:
            _gh(_VIEW)
            _gh(_VIEW)
        assert watch.limit is not None
        with github_resource.watch_rate_limit() as watch:
            _gh(_VIEW)
            answers.insert(0, (0, "{}", ""))
            _gh(_VIEW)
        assert watch.limit is None
        # With the flag off, nothing is classified.
        with (
            pr_resource.github_read_budget_scope(False),
            github_resource.watch_rate_limit() as off,
        ):
            assert _gh(_VIEW) == (0, "{}", "")
        assert off.limit is None
    # A rate limit never stops a call from running.
    assert calls.started == 6


def _accounts(state: str, error: str | None = None) -> str:
    account = {"login": "octo", "active": True, "state": state, "host": _HOST}
    if error is not None:
        account["error"] = error
    return json.dumps({"hosts": {_HOST: [account]}})


def test_the_page_hears_of_the_limit_and_a_rate_limited_sign_in_check_is_no_answer(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _k: None)
    clock = [0.0]
    monkeypatch.setattr(github_resource, "_accounts_clock", lambda: clock[0])
    answers.extend([(0, _accounts("success"), ""), _REST_LIMIT])

    first = github_resource._reference_info("/root", _PR)
    # GitHub's own limit says no reset time, so the page says reads resume shortly.
    assert first["rate_limited"] == {"kind": "primary", "host": _HOST}
    assert (first["pr_read"], first["pr_read_reason"]) == ("no_answer", "rate_limited")
    assert first["pr"] is None

    # The token check now fails on the limit too: the last good listing stands, as no answer.
    clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    answers.extend(
        [(1, _accounts("error", "API rate limit exceeded for user ID 1."), ""), _GRAPHQL_LIMIT]
    )
    again = github_resource._reference_info("/root", _PR)
    assert [account["state"] for account in again["accounts"]] == ["success"]
    assert "error" not in again["accounts"][0] and "_error" not in again["accounts"][0]
    assert again["accounts_check"] == "failed"
    assert again["rate_limited"]["host"] == _HOST
    assert (again["pr_read"], again["pr_read_reason"]) == ("no_answer", "rate_limited")

    with pr_resource.github_read_budget_scope(False):
        answers.append(_REST_LIMIT)
        off = github_resource._reference_info("/root", _PR)
    assert "rate_limited" not in off


def test_a_token_check_failing_otherwise_is_a_failing_sign_in(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _k: None)
    # An earlier read ran into a secondary limit; it says nothing about this check.
    answers.extend([(1, "", "You have exceeded a secondary rate limit."), (0, "{}", "")])
    _gh(_VIEW)
    answers.clear()
    answers.extend([(1, _accounts("error", "HTTP 401: Bad credentials"), ""), _UNAUTHORIZED])

    info = github_resource._reference_info("/root", _PR)

    assert [account["state"] for account in info["accounts"]] == ["error"]
    assert "accounts_check" not in info
    assert "rate_limited" not in info


_OTHER_HOST = "limited.example.com"
_OTHER_PR = PullRequestRef.from_url(f"https://{_OTHER_HOST}/example/app/pull/3")


def _listing(**errors: str | None) -> str:
    """One account per host: ``_HOST`` and ``_OTHER_HOST``'s check errors, None for a pass."""
    hosts = {}
    for host, error in ((_HOST, errors.get("host")), (_OTHER_HOST, errors.get("other"))):
        account = {"login": "octo", "active": True, "host": host}
        account.update({"state": "error", "error": error} if error else {"state": "success"})
        hosts[host] = [account]
    return json.dumps({"hosts": hosts})


@pytest.mark.parametrize("cached", [False, True], ids=["no-last-good", "last-good"])
def test_a_rate_limit_on_one_host_keeps_another_hosts_failing_sign_in(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _k: None)
    clock = [0.0]
    monkeypatch.setattr(github_resource, "_accounts_clock", lambda: clock[0])
    if cached:
        answers.extend([(0, _listing(), ""), _UNAUTHORIZED])
        github_resource._reference_info("/root", _PR)
        clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    # The other host's check ran into a limit; this host's answered that its token is bad.
    mixed = _listing(host="HTTP 401: Bad credentials", other="API rate limit exceeded for user.")
    answers.extend([(1, mixed, ""), _UNAUTHORIZED, _UNAUTHORIZED])

    here = github_resource._reference_info("/root", _PR)
    there = github_resource._reference_info("/root", _OTHER_PR)

    # This host's answered failure stands, unmarked, so the page asks for a sign-in.
    assert [account["state"] for account in here["accounts"]] == ["error"]
    assert "accounts_check" not in here
    # Only the rate-limited host's check is no answer: its last good account, or it unchecked.
    assert [account["state"] for account in there["accounts"]] == (
        ["success"] if cached else [None]
    )
    assert there["accounts_check"] == "failed"

    # Next, both hosts' checks are rate limited: a kept listing has this host's rejection,
    # never the success it answered before; with none kept, it's listed unchecked.
    clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    limited = "API rate limit exceeded for user."
    answers.extend([(1, _listing(host=limited, other=limited), ""), _UNAUTHORIZED])
    later = github_resource._reference_info("/root", _PR)
    assert [account["state"] for account in later["accounts"]] == (["error"] if cached else [None])
    assert later["accounts_check"] == "failed"
    # Keeping the answered host didn't renew the kept listing: it ages out on its first schedule,
    # so no older state comes back, and the login is listed unchecked.
    clock[0] = github_resource._ACCOUNTS_LAST_GOOD_SECONDS + 1
    answers.extend([(1, _listing(host=limited, other=limited), ""), _UNAUTHORIZED])
    aged = github_resource._reference_info("/root", _PR)["accounts"]
    assert [account["state"] for account in aged] == [None]


def _two_logins(octo: str | None = None, work: str | None = None, active: str = "octo") -> str:
    """Two logins on ``_HOST``, ``active`` active: each one's check error, None for a pass."""
    accounts = []
    for login, error in (("octo", octo), ("work", work)):
        account = {"login": login, "active": login == active, "host": _HOST}
        account.update({"state": "error", "error": error} if error else {"state": "success"})
        accounts.append(account)
    return json.dumps({"hosts": {_HOST: accounts}})


@pytest.mark.parametrize("cache", ["absent", "valid", "expired", "switched"])
def test_a_rate_limited_login_keeps_a_healthy_login_on_its_host_to_switch_to(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch, cache: str
) -> None:
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _k: None)
    clock = [0.0]
    monkeypatch.setattr(github_resource, "_accounts_clock", lambda: clock[0])
    if cache != "absent":
        answers.extend([(0, _two_logins(), ""), _UNAUTHORIZED])
        github_resource._reference_info("/root", _PR)
        clock[0] += (
            github_resource._ACCOUNTS_FRESH_SECONDS + 1
            if cache != "expired"
            else github_resource._ACCOUNTS_LAST_GOOD_SECONDS + 1
        )
    if cache == "switched":
        # The host's active login is now `work`, and both checks ran into a limit: each
        # keeps its last state, but who is active is what gh says now, refresh after refresh.
        limit = "API rate limit exceeded for user."
        for _ in range(2):
            answers.extend([(1, _two_logins(limit, limit, active="work"), ""), _UNAUTHORIZED])
            info = github_resource._reference_info("/root", _PR)
            clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
            active = {account["login"]: account["active"] for account in info["accounts"]}
            assert active == {"octo": False, "work": True}
            assert {account["state"] for account in info["accounts"]} == {"success"}
            assert info["selected_account"] == "work"
        # gh then gives no listing at all: the kept one says the same.
        answers.extend([(1, "not json", ""), _UNAUTHORIZED])
        info = github_resource._reference_info("/root", _PR)
        assert info["selected_account"] == "work"
        return
    # The active login's check ran into a limit; the other login's check passed.
    answers.extend([(1, _two_logins(octo="API rate limit exceeded for user."), ""), _UNAUTHORIZED])

    info = github_resource._reference_info("/root", _PR)

    states = {account["login"]: account["state"] for account in info["accounts"]}
    # The healthy login stands, and the limited one is still listed, so either can be picked:
    # as it last checked while that's kept, else as unchecked.
    assert states == {"work": "success", "octo": "success" if cache == "valid" else None}
    assert info["selected_account"] == "octo"
    assert info["accounts_check"] == "failed"


@pytest.mark.parametrize("cached", [False, True], ids=["no-last-good", "last-good"])
def test_a_listing_with_every_login_rate_limited_still_says_which_logins_there_are(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _k: None)
    clock = [0.0]
    monkeypatch.setattr(github_resource, "_accounts_clock", lambda: clock[0])
    if cached:
        answers.extend([(0, _two_logins(), ""), _UNAUTHORIZED])
        github_resource._reference_info("/root", _PR)
        clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    # `octo` has since signed out; `work`, the only login left, is rate limited.
    work = {"login": "work", "active": True, "host": _HOST, "state": "error"}
    work["error"] = "API rate limit exceeded for user."
    answers.extend([(1, json.dumps({"hosts": {_HOST: [work]}}), ""), _UNAUTHORIZED, _UNAUTHORIZED])

    info = github_resource._reference_info("/root", _PR)
    other = github_resource._reference_info("/root", _OTHER_PR)

    # The listing still says who is signed in: `work` as it last checked, else unchecked,
    # and never the signed-out `octo`.
    states = {account["login"]: account["state"] for account in info["accounts"]}
    assert states == {"work": "success" if cached else None}
    assert info["accounts_check"] == "failed"
    # Only this host's check went unanswered.
    assert "accounts_check" not in other


def test_a_failure_reports_only_its_own_answers_limit(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    # A call GitHub rate limited, then a read failing on its own: that's no rate limit.
    answers.extend([_GRAPHQL_LIMIT, _UNAUTHORIZED])
    _gh(_VIEW)
    with pytest.raises(ValueError) as failed:
        github_resource._pr_changed_files("/root", _PR)
    assert not isinstance(failed.value, RateLimitedError)
    # The read GitHub rate limited says so.
    answers.append(_REST_LIMIT)
    with pytest.raises(RateLimitedError) as limited:
        github_resource._pr_changed_files("/root", _PR)
    assert str(limited.value) == (
        f"GitHub is rate limiting the host's login on {_HOST}. Reads resume shortly."
    )


def test_review_conversations_say_the_limit_their_read_ran_into(
    answers: list[tuple[int | None, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import github_review_threads

    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    answers.append(_GRAPHQL_LIMIT)
    with pytest.raises(RateLimitedError) as refused:
        github_review_threads.read_threads("/root", _PR)
    assert refused.value.reason == "rate_limited"
    assert f"rate limiting the host's login on {_HOST}" in str(refused.value)

    with pr_resource.github_read_budget_scope(False), pytest.raises(ValueError) as off:
        answers.append(_GRAPHQL_LIMIT)
        github_review_threads.read_threads("/root", _PR)
    assert not isinstance(off.value, RateLimitedError)
    assert str(off.value) == "GitHub could not load review conversations."


def _answer_by_command(
    monkeypatch: pytest.MonkeyPatch, answers: dict[tuple[str, str], tuple[int | None, str, str]]
) -> list[list[str]]:
    """Stub the ``gh`` process: each command's answer, by its first two words."""
    started: list[list[str]] = []
    real_run = github_resource._run

    def run(argv: list[str], **kwargs: object) -> tuple[int | None, str, str]:
        if argv[0] == "git":
            return real_run(argv, **kwargs)  # type: ignore[arg-type]
        words = argv[1:] if argv[0].endswith("gh") else argv
        started.append(words)
        return answers.get((words[0], words[1]), (0, "{}", ""))

    monkeypatch.setattr(github_resource, "_run", run)
    return started


def test_a_zero_exit_rate_limited_account_check_is_never_a_sign_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `gh auth status --json` exits zero and names the limit in the account's error.
    limited = (0, _accounts("error", "API rate limit exceeded for user ID 1."), "")
    started = _answer_by_command(monkeypatch, {("auth", "status"): limited})

    answer = github_resource._read_accounts("/root")

    # No listing to keep: the login is listed unchecked, and no plain `gh auth status` turns
    # the limit into a sign-out.
    assert not answer.authenticated
    assert [(a["login"], a["state"]) for a in answer.accounts] == [("octo", None)]
    assert answer.unanswered_hosts == {_HOST}
    assert started == [["auth", "status", "--json", "hosts"]]

    # With the flag off, the check reads as a failing sign-in, as before.
    github_resource._forget_gh_accounts()
    with pr_resource.github_read_budget_scope(False):
        off = github_resource._read_accounts("/root")
    assert not off.authenticated and not off.unanswered
    assert [account["state"] for account in off.accounts] == ["error"]
    assert "_error" not in off.accounts[0]

    # Turning the flag over takes effect at the next read, though the listing is cached.
    github_resource._forget_gh_accounts()
    started.clear()
    with pr_resource.github_read_budget_scope(True):
        assert github_resource._list_accounts("/root")[1][0]["state"] is None
    with pr_resource.github_read_budget_scope(False):
        assert github_resource._list_accounts("/root")[1][0]["state"] == "error"
    with pr_resource.github_read_budget_scope(True):
        assert github_resource._list_accounts("/root")[1][0]["state"] is None
    assert len(started) == 3


def test_a_refresh_in_flight_across_a_flag_turn_is_never_served_to_the_other_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited = (0, _accounts("error", "API rate limit exceeded for user ID 1."), "")
    entered, gate = threading.Event(), threading.Event()

    def run(argv: list[str], **_: object) -> tuple[int | None, str, str]:
        if not entered.is_set():
            # Hold the first refresh's answer until the flag has turned.
            entered.set()
            assert gate.wait(10)
        return limited

    monkeypatch.setattr(github_resource, "_run", run)
    seen: dict[str, str | None] = {}

    def read(name: str, budget: bool) -> None:
        with pr_resource.github_read_budget_scope(budget):
            seen[name] = github_resource._list_accounts("/root")[1][0]["state"]

    on = threading.Thread(target=read, args=("on", True))
    on.start()
    assert entered.wait(10)
    # Turned off while the flag-on refresh is in flight; this read waits on it.
    waiting = threading.Thread(target=read, args=("waiting", False))
    waiting.start()
    time.sleep(0.2)
    gate.set()
    on.join(10)
    waiting.join(10)
    read("after", False)

    assert seen == {"on": None, "waiting": "error", "after": "error"}


def _workspace_checkout(tmp_path: Path) -> Path:
    """A git checkout on a branch with one commit, whose ``origin`` is on the held host."""
    root = tmp_path / "work"
    root.mkdir()
    for argv in (
        ["init", "-q", "-b", "feature"],
        ["remote", "add", "origin", f"https://{_HOST}/example/app.git"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
    ):
        subprocess.run(["git", *argv], cwd=root, check=True)
    return root


def test_workspace_discovery_reports_the_limit_and_never_a_sign_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace_checkout(tmp_path)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github_resource, "_known_github_host", lambda host: host == _HOST)
    monkeypatch.setattr(github_resource, "_account_token_for", lambda *_a: None)
    limited = (0, _accounts("error", "API rate limit exceeded for user ID 1."), "")
    started = _answer_by_command(
        monkeypatch,
        {
            ("auth", "status"): limited,
            ("pr", "view"): _GRAPHQL_LIMIT,
            ("repo", "view"): _REST_LIMIT,
        },
    )

    info = github_resource._workspace_github_info(str(root))

    # The rate-limited account check isn't followed by a plain one.
    assert [argv for argv in started if argv[:2] == ["auth", "status"]] == [
        ["auth", "status", "--json", "hosts"]
    ]
    assert info["rate_limited"]["kind"] == "primary"
    assert [(a["login"], a["state"]) for a in info["accounts"]] == [("octo", None)]
    assert info["accounts_check"] == "failed"


def test_the_workspace_branchs_changed_files_and_diff_say_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(_workspace_checkout(tmp_path))
    monkeypatch.setattr(github_resource, "_known_github_host", lambda host: host == _HOST)
    monkeypatch.setattr(github_resource, "_account_token_for", lambda *_a: None)
    _answer_by_command(
        monkeypatch,
        {("pr", "view"): (0, '{"number": 7}', ""), ("api", "--paginate"): _REST_LIMIT},
    )
    with pytest.raises(RateLimitedError):
        github_resource._pr_changed_files(root, None)

    _answer_by_command(
        monkeypatch, {("pr", "view"): (0, '{"number": 7}', ""), ("pr", "diff"): _REST_LIMIT}
    )
    with pytest.raises(RateLimitedError):
        github_resource._pr_patch(root, None)
