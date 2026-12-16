"""With github_read_budget on, an unchanged PR's conversation isn't read again for 5 min."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from omnigent.runner import github_resource, pr_resource

_URL = "https://ghe.example.com/example/app/pull/7"


@pytest.fixture
def conversation_reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    reads: list[list[str]] = []

    def gh(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
        reads.append(argv)
        node = {"id": f"IC_{len(reads)}", "body": f"Read {len(reads)}", "author": {"login": "o"}}
        # Who GitHub answered as: the token given, else gh's active account at this moment.
        viewer = kwargs.get("token") or _ACTIVE[0]
        pull_request = {
            "comments": {"nodes": [node]},
            "timelineItems": {
                "nodes": [{"id": f"Read {len(reads)}", "viewer": viewer}],
                "pageInfo": {"hasPreviousPage": False},
            },
        }
        return 0, json.dumps({"data": {"repository": {"pullRequest": pull_request}}}), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource, "_CHANGED_CONVERSATIONS", {})
    monkeypatch.setattr(github_resource, "_gh_active_token", lambda _root, _host: _ACTIVE[0])
    _ACTIVE[0] = "ambient-token"
    return reads


# The token of gh's active account, as `gh auth token` gives it; None when it can't say.
_ACTIVE: list[str | None] = ["ambient-token"]


def _refresh(updated_at: str | None = "2026-12-11T12:00:00Z") -> dict[str, Any]:
    data: dict[str, Any] = {"url": _URL, "comments": [], "updatedAt": updated_at}
    github_resource._refresh_conversation(data, cwd="/root", token=None, expected_host=None)
    return data


def _bodies(data: dict[str, Any]) -> list[str]:
    """Which read the conversation came from, as its timeline names it."""
    return [node["id"] for node in data["timelineItems"]["nodes"]]


def test_an_unchanged_pr_reuses_its_conversation_until_it_moves_or_ages(
    conversation_reads: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(github_resource, "_conversation_clock", lambda: now[0])
    # gh's own cache: a `--cache` read gives the last answer back while it's 30 s old.
    read, gh_cache = github_resource._gh, {}

    def cached_gh(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
        if "--cache" in argv and "answer" in gh_cache:
            return gh_cache["answer"]
        gh_cache["answer"] = read(argv, **kwargs)
        return gh_cache["answer"]

    monkeypatch.setattr(github_resource, "_gh", cached_gh)

    assert _bodies(_refresh()) == ["Read 1"]
    assert _bodies(_refresh()) == ["Read 1"]
    assert len(conversation_reads) == 1

    # A new comment, review or push moves updatedAt: the next read is GitHub's, never gh's
    # cached copy from before, and it stands once gh's cache window ends.
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 2"]
    gh_cache.clear()
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 2"]
    monkeypatch.setattr(github_resource, "_gh", read)
    # Reactions and edits don't, so the kept copy lasts 5 minutes at most.
    now[0] += github_resource._CONVERSATION_REUSE_SECONDS
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 3"]
    # The host's own change to the conversation reads it fresh.
    github_resource.conversation_changed(_URL)
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 4"]
    # Without updatedAt, as from an older gh, nothing is kept: gh's cached read stands as
    # with the flag off, and an empty updatedAt never matches a kept copy.
    github_resource._CHANGED_CONVERSATIONS.clear()
    github_resource._kept_conversations.clear()
    for missing in (None, "", ""):
        _refresh(missing)
        assert "--cache" in conversation_reads[-1]
    assert len(conversation_reads) == 7
    assert not github_resource._kept_conversations


def test_the_hosts_own_edit_or_reaction_stays_after_gh_cache_window_ends(
    conversation_reads: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _bodies(_refresh()) == ["Read 1"]
    # The host edits a comment or reacts; neither moves updatedAt.
    github_resource.conversation_changed(_URL)
    assert _bodies(_refresh()) == ["Read 2"]
    # gh's cache window ends: the next read must not bring back the copy from before the edit.
    github_resource._CHANGED_CONVERSATIONS.clear()
    assert _bodies(_refresh()) == ["Read 3"]

    # A change made while a read runs keeps that read from standing in for the next.
    read = github_resource._gh

    def changed_while_reading(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
        github_resource.conversation_changed(_URL)
        return read(argv, **kwargs)

    monkeypatch.setattr(github_resource, "_gh", changed_while_reading)
    github_resource._CHANGED_CONVERSATIONS.clear()
    github_resource._kept_conversations.clear()
    assert _bodies(_refresh()) == ["Read 4"]
    monkeypatch.setattr(github_resource, "_gh", read)
    github_resource._CHANGED_CONVERSATIONS.clear()
    assert _bodies(_refresh()) == ["Read 5"]

    # So does a change landing after the read's last check, just as it keeps its answer.
    class ChangedAsItKeeps:
        def __init__(self) -> None:
            self.lock, self.armed = threading.Lock(), False

        def __enter__(self) -> None:
            if self.armed:
                self.armed = False
                github_resource.conversation_changed(_URL)
            self.lock.acquire()

        def __exit__(self, *_args: object) -> None:
            self.lock.release()

    lock = ChangedAsItKeeps()
    monkeypatch.setattr(github_resource, "_kept_conversations_lock", lock)

    def read_then_arm(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
        answer = read(argv, **kwargs)
        lock.armed = True
        return answer

    monkeypatch.setattr(github_resource, "_gh", read_then_arm)
    github_resource._kept_conversations.clear()
    assert _bodies(_refresh()) == ["Read 6"]
    monkeypatch.setattr(github_resource, "_gh", read)
    # The change's mark ends with gh's cache window: the read from before it never returns.
    github_resource._CHANGED_CONVERSATIONS.clear()
    assert _bodies(_refresh()) == ["Read 7"]


def test_with_the_flag_off_every_read_reads_the_conversation(
    conversation_reads: list[list[str]],
) -> None:
    with pr_resource.github_read_budget_scope(False):
        assert _bodies(_refresh()) == ["Read 1"]
        assert _bodies(_refresh()) == ["Read 2"]
    assert len(conversation_reads) == 2
    assert not github_resource._kept_conversations


def test_accounts_keep_their_own_conversations(
    conversation_reads: list[list[str]],
) -> None:
    for token in (None, "token-a", "token-b", "token-a"):
        data: dict[str, Any] = {"url": _URL, "comments": [], "updatedAt": "2026-12-11T12:00:00Z"}
        github_resource._refresh_conversation(data, cwd="/root", token=token, expected_host=None)
    # gh's active account, `ambient-token`, keeps its own as well.
    assert len(conversation_reads) == 3
    assert all("token" not in str(key) for key in github_resource._kept_conversations)

    # With no account chosen, another active account never sees the last one's copy.
    _ACTIVE[0] = "token-c"
    assert _bodies(_refresh()) == ["Read 4"]
    # An active account gh can't name keeps nothing.
    _ACTIVE[0] = None
    assert _bodies(_refresh()) == ["Read 5"]
    assert _bodies(_refresh()) == ["Read 6"]


def test_a_conversation_is_read_as_the_account_it_is_kept_for(
    conversation_reads: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _viewer(data: dict[str, Any]) -> str:
        return data["timelineItems"]["nodes"][0]["viewer"]

    # gh's active account switches from token-a to token-b just after it was looked up.
    def looked_up_then_switched(_root: str, _host: str) -> str | None:
        looked_up, _ACTIVE[0] = _ACTIVE[0], "token-b"
        return looked_up

    _ACTIVE[0] = "token-a"
    monkeypatch.setattr(github_resource, "_gh_active_token", looked_up_then_switched)
    assert _viewer(_refresh()) == "token-a"
    # Back on token-a, its kept copy is token-a's own answer.
    _ACTIVE[0] = "token-a"
    monkeypatch.setattr(github_resource, "_gh_active_token", lambda _root, _host: _ACTIVE[0])
    assert _viewer(_refresh()) == "token-a"
    assert len(conversation_reads) == 1

    # A sandbox has a single identity: it reads with no token, as its writes do, and keeps it.
    github_resource._kept_conversations.clear()
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: True)
    monkeypatch.setattr(github_resource, "_gh_active_token", lambda _root, _host: pytest.fail())
    _refresh()
    _refresh()
    assert len(conversation_reads) == 2
