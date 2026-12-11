"""With github_read_budget on, an unchanged PR's conversation isn't read again for 5 min."""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.runner import github_resource, pr_resource

_URL = "https://ghe.example.com/example/app/pull/7"


@pytest.fixture
def conversation_reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    reads: list[list[str]] = []

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        reads.append(argv)
        node = {"id": f"IC_{len(reads)}", "body": f"Read {len(reads)}", "author": {"login": "o"}}
        pull_request = {
            "comments": {"nodes": [node]},
            "timelineItems": {
                "nodes": [{"id": f"Read {len(reads)}"}],
                "pageInfo": {"hasPreviousPage": False},
            },
        }
        return 0, json.dumps({"data": {"repository": {"pullRequest": pull_request}}}), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    monkeypatch.setattr(github_resource, "_known_github_host", lambda _host: True)
    monkeypatch.setattr(github_resource, "_CHANGED_CONVERSATIONS", {})
    return reads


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

    assert _bodies(_refresh()) == ["Read 1"]
    assert _bodies(_refresh()) == ["Read 1"]
    assert len(conversation_reads) == 1

    # A new comment, review or push moves updatedAt.
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 2"]
    # Reactions and edits don't, so the kept copy lasts 5 minutes at most.
    now[0] += github_resource._CONVERSATION_REUSE_SECONDS
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 3"]
    # The host's own change to the conversation reads it fresh.
    github_resource.conversation_changed(_URL)
    assert _bodies(_refresh("2026-12-11T12:01:00Z")) == ["Read 4"]
    # So does an answer without updatedAt, as from an older gh.
    assert _bodies(_refresh(None)) == ["Read 5"]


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
    assert len(conversation_reads) == 3
    assert all("token" not in str(key) for key in github_resource._kept_conversations)
