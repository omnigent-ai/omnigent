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
            return 0, json.dumps({"token": self._token(env)}), ""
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

    stamp = _stamp(answer)
    assert "login" not in stamp and "account" not in stamp
    assert stamp["login_unresolved"] == reason
    # The read itself ran as an unmarked one would.
    assert answer["token"] is None
    # A failed login check isn't kept: the next call asks again.
    if failure == "user_unauthorized":
        gh.user_status = 0
        again = metadata.run_marked(
            "GetPullRequest", root, _marked(pr_url=PR), lambda: _read_as_today(root)
        )
        assert _stamp(again)["login"] == "active-user"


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


def test_the_capability_is_listed_only_where_logins_can_be_named(
    gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert metadata.capability_features() == (metadata.CAPABILITY,)
    # One local check per process.
    metadata.capability_features()
    assert gh.calls == [["auth", "token", "--help"]]

    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    assert metadata.capability_features() == ()
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)

    metadata.set_host_id(None)
    assert metadata.capability_features() == ()
    metadata.set_host_id("host-1")

    metadata.reset_for_tests()
    gh.token_help = "Flags:\n  -h, --hostname string\n"
    assert metadata.capability_features() == ()


def test_no_token_appears_in_any_answer_error_or_log(
    tmp_path: Path, gh: FakeGh, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    root = str(tmp_path)
    seen: list[str] = []

    def record(answer: dict[str, Any]) -> None:
        stamp = dict(_stamp(answer))
        seen.append(json.dumps(stamp))

    record(metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), dict))
    gh.user_status = 401
    metadata.reset_for_tests()
    record(metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), dict))
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: "saved-user")
    record(metadata.run_marked("UpdateLabels", root, _marked(pr_url=PR), dict))
    monkeypatch.setenv("GH_TOKEN", ENV_TOKEN)
    record(metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), dict))

    def failing() -> dict[str, Any]:
        raise ValueError("GitHub refused the change")

    with pytest.raises(ValueError) as refused:
        metadata.run_marked("GetPullRequest", root, _marked(pr_url=PR), failing)
    seen.append(str(refused.value))

    text = "\n".join([*seen, caplog.text])
    for token in (ACTIVE_TOKEN, SAVED_TOKEN, ENV_TOKEN):
        assert token not in text


def test_read_at_never_goes_back_within_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([5_000_000_000, 4_000_000_000, 4_000_000_000, 6_000_000_000])
    monkeypatch.setattr(metadata.time, "time_ns", lambda: next(clock))

    stamps = [metadata.next_read_at() for _ in range(4)]

    assert stamps == [5_000, 5_001, 5_002, 6_000]
