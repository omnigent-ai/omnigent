"""The stamps a marked pull request call's answer carries, and the token it reads with.

Only the ``gh`` process is faked, so token lookups, the login check and the reads a call
makes run as they really do. No call reaches GitHub.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner.session_prs import PullRequestRef

GHES = "code.example.com"
PR = "https://github.com/example-org/example-repo/pull/7"
GHES_PR = f"https://{GHES}/example-org/example-repo/pull/7"
ACTIVE_TOKEN = "gho_example_active_token_value"
SAVED_TOKEN = "gho_example_saved_token_value"
SWITCHED_TOKEN = "gho_example_switched_token_value"
ENV_TOKEN = "ghp_example_environment_token_value"
LOGINS = {
    ACTIVE_TOKEN: "active-user",
    SAVED_TOKEN: "saved-user",
    SWITCHED_TOKEN: "switched-user",
    ENV_TOKEN: "env-user",
}
ENV_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


class FakeGh:
    """Answers ``gh`` as a host with one active and one saved account would."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.active_token: str | None = ACTIVE_TOKEN
        self.saved_tokens: dict[str, str] = {"saved-user": SAVED_TOKEN}
        self.user_status = 0
        self.token_help = "Flags:\n  -h, --hostname string\n  -u, --user string\n"

        def run(
            argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
        ) -> tuple[int | None, str, str]:
            assert argv[0] == "gh", argv
            self.calls.append(argv[1:])
            self.envs.append(env)
            return self._answer(argv[1:], env)

        monkeypatch.setattr(github, "_run", run)

    def _token(self, env: dict[str, str] | None) -> str | None:
        source = env if env is not None else dict(os.environ)
        return source.get("GH_TOKEN") or source.get("GH_ENTERPRISE_TOKEN")

    def _answer(self, args: list[str], env: dict[str, str] | None) -> tuple[int | None, str, str]:
        if args[:3] == ["auth", "token", "--help"]:
            return 0, self.token_help, ""
        if args[:3] == ["auth", "token", "--user"]:
            token = self.saved_tokens.get(args[3])
            return (0, f"{token}\n", "") if token else (1, "", "no account")
        if args[:2] == ["auth", "token"]:
            # gh answers with an environment token first, as it reads with one.
            environment = self._token(env) or next(
                (os.environ[name] for name in ENV_VARIABLES if os.environ.get(name)), None
            )
            token = environment or self.active_token
            return (0, f"{token}\n", "") if token else (1, "", "not logged in")
        if len(args) >= 4 and args[0:2] == ["api", "--hostname"] and args[3] == "user":
            token = self._token(env)
            if self.user_status or token not in LOGINS:
                return 1, "", f"HTTP 401: Bad credentials (token {token})"
            return 0, f"{LOGINS[token]}\n", ""
        if args[:2] == ["api", "probe"]:
            return 0, json.dumps({"token": self._token(env)}), "gh: notice: rate limit 4999/5000\n"
        raise AssertionError(f"unexpected gh call {args}")


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """No configured gh hosts, no environment tokens, no saved account and no sandbox."""
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.delenv("GH_HOST", raising=False)
    for name in ENV_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    metadata.reset_for_tests()
    metadata.set_host_id("host-1")
    yield
    metadata.reset_for_tests()
    metadata.set_host_id(None)


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    return FakeGh(monkeypatch)


def _read_as_today(root: str, pr_url: str = PR) -> dict[str, Any]:
    """A read that runs ``gh`` as the PR's reads do: with ``_pr_token``'s answer."""
    token = github._pr_token(root, PullRequestRef.from_url(pr_url))
    _rc, out, _ = github._gh(["api", "probe"], cwd=root, token=token)
    return json.loads(out)


def _marked(name: str = "GetPullRequest", **fields: Any) -> Any:
    return SimpleNamespace(pull_request_metadata_sdk=True, **fields)


def _stamp(answer: dict[str, Any]) -> dict[str, Any]:
    return answer[metadata.STAMP_KEY]


def test_only_a_marked_call_to_a_stamped_method_is_marked() -> None:
    assert metadata.marked("GetPullRequest", _marked(pr_url=PR))
    assert not metadata.marked("GetPullRequest", SimpleNamespace(pull_request_metadata_sdk=False))
    assert not metadata.marked("GetPullRequest", SimpleNamespace(pr_url=PR))
    assert not metadata.marked("ListPullRequestFiles", _marked(pr_url=PR))


def test_a_marked_read_uses_the_active_accounts_own_token_and_names_its_login(
    tmp_path: Path, gh: FakeGh
) -> None:
    root = str(tmp_path)
    answer = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert answer["token"] == ACTIVE_TOKEN
    stamp = _stamp(answer)
    assert stamp["login"] == "active-user"
    assert stamp["account"] == "active"
    assert stamp["host_id"] == "host-1"
    assert isinstance(stamp["boot_id"], str) and stamp["boot_id"]
    assert isinstance(stamp["read_at"], int)


def test_a_marked_read_of_a_repository_with_a_saved_account_reads_as_it(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys: list[str] = []

    def preference(key: str) -> str:
        keys.append(key)
        return "saved-user"

    monkeypatch.setattr(github._config, "github_account_preference", preference)
    root = str(tmp_path)

    answer = metadata.run_marked(
        "UpdateLabels", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert answer["token"] == SAVED_TOKEN
    assert _stamp(answer) | {"read_at": 0, "boot_id": ""} == {
        "read_at": 0,
        "host_id": "host-1",
        "boot_id": "",
        "login": "saved-user",
        "account": "saved",
    }
    # The key is the host-wide one for host/owner/repo.
    assert set(keys) == {"github.com/example-org/example-repo"}
    # The saved login is the one asked about; no GET /user names it.
    assert not any(call[:2] == ["api", "--hostname"] for call in gh.calls)


def test_a_gh_auth_switch_inside_the_accounts_cache_names_the_account_that_read(
    tmp_path: Path, gh: FakeGh
) -> None:
    """The login comes from the token each call reads with, never a cached listing."""
    root = str(tmp_path)
    first = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )
    gh.active_token = SWITCHED_TOKEN
    second = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert (first["token"], _stamp(first)["login"]) == (ACTIVE_TOKEN, "active-user")
    assert (second["token"], _stamp(second)["login"]) == (SWITCHED_TOKEN, "switched-user")


def test_the_login_of_a_token_is_looked_up_once(tmp_path: Path, gh: FakeGh) -> None:
    root = str(tmp_path)
    for _ in range(3):
        metadata.run_marked(
            "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
        )

    assert sum(call[:2] == ["api", "--hostname"] for call in gh.calls) == 1


@pytest.mark.parametrize(
    ("variable", "pr_url"),
    [
        ("GH_TOKEN", PR),
        ("GITHUB_TOKEN", PR),
        ("GH_ENTERPRISE_TOKEN", GHES_PR),
        ("GITHUB_ENTERPRISE_TOKEN", GHES_PR),
    ],
)
def test_an_environment_token_stays_the_account_and_is_named(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch, variable: str, pr_url: str
) -> None:
    monkeypatch.setenv(variable, ENV_TOKEN)
    monkeypatch.setenv("GH_HOST", GHES)
    gh.active_token = None
    root = str(tmp_path)

    answer = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=pr_url), lambda: _read_as_today(root, pr_url)
    )

    assert answer["token"] == ENV_TOKEN
    assert _stamp(answer)["login"] == "env-user"
    assert _stamp(answer)["account"] == "env"


def test_merging_as_a_chosen_account_is_stamped_chosen(tmp_path: Path, gh: FakeGh) -> None:
    answer = metadata.run_marked(
        "MergePullRequestAsAccount",
        str(tmp_path),
        _marked(pr_url=PR, account="other-user"),
        lambda: {"object": "session.github.pr_merge"},
    )

    assert _stamp(answer)["login"] == "other-user"
    assert _stamp(answer)["account"] == "chosen"
    # It reads with the account it was asked to use: nothing is looked up.
    assert gh.calls == []


def test_list_stats_are_named_by_the_batchs_own_viewer(tmp_path: Path, gh: FakeGh) -> None:
    answer = metadata.run_marked(
        "GetPullRequestListStats",
        str(tmp_path),
        _marked(pr_urls=[PR]),
        lambda: {"object": "list", "reader": "viewer-user", "data": []},
    )

    assert _stamp(answer)["login"] == "viewer-user"
    assert _stamp(answer)["account"] == "active"
    # The batch's own query names the viewer: no token or login lookup runs.
    assert gh.calls == []
    unnamed = metadata.run_marked(
        "GetPullRequestListStats",
        str(tmp_path),
        _marked(pr_urls=[PR]),
        lambda: {"object": "list", "reader": None, "data": []},
    )
    assert "login" not in _stamp(unnamed)
    assert _stamp(unnamed)["login_unresolved"] == "viewer_unknown"


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("no_active_token", "active_token_unavailable"),
        ("user_unauthorized", "login_unknown"),
        ("saved_token_missing", "saved_token_unavailable"),
    ],
)
def test_a_login_that_cant_be_named_reads_as_today_with_no_login(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch, failure: str, reason: str
) -> None:
    if failure == "no_active_token":
        gh.active_token = None
    if failure == "user_unauthorized":
        gh.user_status = 401
    if failure == "saved_token_missing":
        monkeypatch.setattr(github._config, "github_account_preference", lambda _key: "gone-user")
    root = str(tmp_path)

    answer = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    stamp = answer.pop(metadata.STAMP_KEY)
    assert "login" not in stamp and "account" not in stamp
    assert stamp["login_unresolved"] == reason
    # The read itself ran as an unmarked one would.
    assert answer == {"token": None}


def test_a_token_github_wouldnt_name_isnt_asked_about_for_five_minutes(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(metadata.time, "monotonic", lambda: now[0])
    gh.user_status = 401
    root = str(tmp_path)

    def ask() -> dict[str, Any]:
        return metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), dict)

    def lookups() -> int:
        return sum(call[:2] == ["api", "--hostname"] for call in gh.calls)

    assert _stamp(ask())["login_unresolved"] == "login_unknown"
    gh.user_status = 0
    now[0] += 299
    assert _stamp(ask())["login_unresolved"] == "login_unknown"
    assert lookups() == 1
    now[0] += 2
    assert _stamp(ask())["login"] == "active-user"
    assert lookups() == 2


def test_a_change_is_stamped_after_every_gh_call_it_made(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change's answer says what GitHub holds after it, so it is never older than it."""
    clock = [10_000_000_000]
    calls_at: list[int] = []

    def tick() -> int:
        clock[0] += 1_000_000
        return clock[0]

    monkeypatch.setattr(metadata.time, "time_ns", tick)
    root = str(tmp_path)

    def change() -> dict[str, Any]:
        for _ in range(3):
            calls_at.append(tick() // 1_000_000)
            _read_as_today(root)
        return {"object": "session.github.pr_labels"}

    for name in sorted(metadata.CHANGE_METHODS):
        calls_at.clear()
        request = _marked(pr_url=PR, account="other-user")
        answer = metadata.run_marked(name, root, request, change)
        assert _stamp(answer)["read_at"] > max(calls_at), name

    calls_at.clear()
    read = metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), change)
    assert _stamp(read)["read_at"] < min(calls_at)


def test_a_batch_naming_a_repository_with_a_saved_account_names_no_login(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "https://github.com/example-org/other-repo/pull/9"
    monkeypatch.setattr(
        github._config,
        "github_account_preference",
        lambda key: "saved-user" if key == "github.com/example-org/other-repo" else None,
    )

    answer = metadata.run_marked(
        "GetPullRequestListStats",
        str(tmp_path),
        _marked(pr_urls=[PR, other]),
        lambda: {"object": "list", "reader": "viewer-user", "data": []},
    )

    assert "login" not in _stamp(answer)
    assert _stamp(answer)["login_unresolved"] == "saved_account_repository"


@pytest.mark.parametrize(
    ("host", "variable", "account"),
    [
        ("example.ghe.com", "GH_TOKEN", "env"),
        ("example.ghe.com", "GH_ENTERPRISE_TOKEN", "active"),
        (GHES, "GITHUB_TOKEN", "active"),
        (GHES, "GITHUB_ENTERPRISE_TOKEN", "env"),
        ("github.com", "GH_ENTERPRISE_TOKEN", "active"),
    ],
)
def test_an_environment_token_counts_only_for_the_hosts_gh_reads_it_for(
    monkeypatch: pytest.MonkeyPatch, host: str, variable: str, account: str
) -> None:
    monkeypatch.setenv(variable, ENV_TOKEN)

    assert metadata._default_account(host) == account


EMU_LOGIN = "dev-user_example"


def test_a_managed_users_login_is_named_on_the_active_path(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(LOGINS, ACTIVE_TOKEN, EMU_LOGIN)
    root = str(tmp_path)

    answer = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert answer["token"] == ACTIVE_TOKEN
    assert (_stamp(answer)["login"], _stamp(answer)["account"]) == (EMU_LOGIN, "active")


def test_a_managed_users_login_is_named_on_the_saved_path(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.saved_tokens = {EMU_LOGIN: SAVED_TOKEN}
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: EMU_LOGIN)
    root = str(tmp_path)

    answer = metadata.run_marked(
        "UpdateLabels", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert answer["token"] == SAVED_TOKEN
    assert (_stamp(answer)["login"], _stamp(answer)["account"]) == (EMU_LOGIN, "saved")


def test_a_managed_users_login_is_named_on_the_list_stats_and_chosen_paths(
    tmp_path: Path, gh: FakeGh
) -> None:
    stats = metadata.run_marked(
        "GetPullRequestListStats",
        str(tmp_path),
        _marked(pr_urls=[PR]),
        lambda: {"object": "list", "reader": EMU_LOGIN, "data": []},
    )
    chosen = metadata.run_marked(
        "MergePullRequestAsAccount",
        str(tmp_path),
        _marked(pr_url=PR, account=EMU_LOGIN),
        lambda: {"object": "session.github.pr_merge"},
    )

    assert (_stamp(stats)["login"], _stamp(stats)["account"]) == (EMU_LOGIN, "active")
    assert (_stamp(chosen)["login"], _stamp(chosen)["account"]) == (EMU_LOGIN, "chosen")


@pytest.mark.parametrize(
    ("login", "named"),
    [
        ("octo-user", True),
        ("a", True),
        ("dev-user_example", True),
        ("x" * 39, True),
        ("-leading", False),
        ("trailing-", False),
        ("two_under_scores", False),
        ("ends_", False),
        ("_starts", False),
        ("not a login", False),
        ("x" * 40, False),
    ],
)
def test_the_login_pattern_takes_github_logins_and_managed_user_logins(
    login: str, named: bool
) -> None:
    assert bool(metadata._LOGIN.fullmatch(login)) is named


def test_a_chosen_account_that_isnt_a_login_names_no_one(tmp_path: Path, gh: FakeGh) -> None:
    answer = metadata.run_marked(
        "MergePullRequestAsAccount",
        str(tmp_path),
        _marked(pr_url=PR, account="not a login"),
        lambda: {"object": "session.github.pr_merge"},
    )

    assert "login" not in _stamp(answer)
    assert _stamp(answer)["login_unresolved"] == "chosen_account_invalid"


def test_a_sandbox_keeps_todays_path(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    root = str(tmp_path)

    answer = metadata.run_marked(
        "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
    )

    assert answer["token"] is None
    assert _stamp(answer)["login_unresolved"] == "sandbox"
    assert [call[:2] for call in gh.calls] == [["api", "probe"]]


def test_the_capability_check_runs_on_its_own_thread_and_lists_nothing_until_it_answers(
    gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    threads: list[str] = []
    answer_check = threading.Event()
    real_answer = gh._answer

    def answer(args: list[str], env: dict[str, str] | None) -> tuple[int | None, str, str]:
        threads.append(threading.current_thread().name)
        assert answer_check.wait(5)
        return real_answer(args, env)

    monkeypatch.setattr(gh, "_answer", answer)

    check = metadata.start_capability_check()
    assert check is not None
    # Listing while the check runs starts nothing and lists nothing.
    assert metadata.capability_features() == ()
    assert metadata.start_capability_check() is None
    answer_check.set()
    check.join(5)

    assert metadata.capability_features() == (
        metadata.CAPABILITY,
        metadata.REVALIDATE_CAPABILITY,
    )
    assert threads == ["pull-request-metadata-check"]
    assert gh.calls == [["auth", "token", "--help"]]


def test_a_capability_check_gh_couldnt_answer_isnt_kept(
    gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(metadata.time, "monotonic", lambda: now[0])
    real_answer = gh._answer
    answers: list[tuple[int | None, str, str]] = [(None, "", "timed out")]

    def answer(args: list[str], env: dict[str, str] | None) -> tuple[int | None, str, str]:
        return answers.pop(0) if answers else real_answer(args, env)

    monkeypatch.setattr(gh, "_answer", answer)

    first = metadata.start_capability_check()
    assert first is not None
    first.join(5)
    assert metadata.capability_features() == ()
    # Not again within a minute: listing starts no check.
    assert len(gh.calls) == 1
    now[0] += 61
    assert metadata.capability_features() == ()
    for thread in __import__("threading").enumerate():
        if thread.name == "pull-request-metadata-check":
            thread.join(5)

    assert metadata.capability_features() == (
        metadata.CAPABILITY,
        metadata.REVALIDATE_CAPABILITY,
    )
    assert len(gh.calls) == 2


def test_the_capability_is_listed_only_where_logins_can_be_named(
    gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata.reset_for_tests(token_user_flag=True)
    assert metadata.capability_features() == (
        metadata.CAPABILITY,
        metadata.REVALIDATE_CAPABILITY,
    )

    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    assert metadata.capability_features() == ()
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)

    metadata.set_host_id(None)
    assert metadata.capability_features() == ()
    metadata.set_host_id("host-1")

    metadata.reset_for_tests(token_user_flag=False)
    assert metadata.capability_features() == ()
    assert gh.calls == []


def test_no_token_appears_in_any_full_answer_error_or_log(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Even an operation that passes gh's own error text on keeps every token out."""
    caplog.set_level(logging.DEBUG)
    root = str(tmp_path)
    seen: list[str] = []

    def with_stderr() -> dict[str, Any]:
        token = github._pr_token(root, PullRequestRef.from_url(PR))
        _rc, out, err = github._gh(["api", "probe"], cwd=root, token=token)
        digest = __import__("hashlib").sha256(str(json.loads(out)["token"]).encode()).hexdigest()
        return {"token_digest": digest, "stderr": err}

    def ask(name: str = "GetPullRequest") -> None:
        seen.append(json.dumps(metadata.run_marked(name, root, _marked(pr_url=PR), with_stderr)))

    ask()
    gh.user_status = 401
    metadata.reset_for_tests()
    ask()
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: "saved-user")
    ask("UpdateLabels")
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    monkeypatch.setenv("GH_TOKEN", ENV_TOKEN)
    gh.user_status = 0
    ask()

    def failing() -> dict[str, Any]:
        raise ValueError("GitHub refused the change")

    with pytest.raises(ValueError) as refused:
        metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), failing)
    seen.append(repr(refused.value))

    text = "\n".join([*seen, caplog.text])
    for token in (ACTIVE_TOKEN, SAVED_TOKEN, ENV_TOKEN):
        assert token not in text


def test_read_at_never_goes_back_within_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([5_000_000_000, 4_000_000_000, 4_000_000_000, 6_000_000_000])
    monkeypatch.setattr(metadata.time, "time_ns", lambda: next(clock))

    stamps = [metadata.next_read_at() for _ in range(4)]

    assert stamps == [5_000, 5_001, 5_002, 6_000]
