# Guards the runner's delivered-text check against what each session last received.
"""The in-memory check a per-turn hook will use to tell whether project text changed."""

from __future__ import annotations

import pytest

from omnigent.runner import session_instructions


@pytest.fixture(autouse=True)
def _private_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_instructions, "_latest", {})


def test_a_session_with_no_delivered_text_compares_as_empty() -> None:
    assert not session_instructions.instructions_changed_since_delivery("sess", "")
    assert session_instructions.instructions_changed_since_delivery("sess", "Ship weekly.")


def test_the_check_follows_the_text_last_delivered() -> None:
    session_instructions.remember_session_instructions("sess", "Ship weekly.")
    assert not session_instructions.instructions_changed_since_delivery("sess", "Ship weekly.")
    assert session_instructions.instructions_changed_since_delivery("sess", "Ship daily.")

    session_instructions.remember_session_instructions("sess", "Ship daily.")
    assert not session_instructions.instructions_changed_since_delivery("sess", "Ship daily.")


def test_clearing_the_text_counts_as_a_change_and_other_sessions_are_unaffected() -> None:
    session_instructions.remember_session_instructions("sess", "Ship weekly.")
    session_instructions.remember_session_instructions("other", "Keep the board.")
    session_instructions.remember_session_instructions("sess", "")
    assert session_instructions.instructions_changed_since_delivery("sess", "Ship weekly.")
    assert not session_instructions.instructions_changed_since_delivery("sess", "")
    assert not session_instructions.instructions_changed_since_delivery("other", "Keep the board.")
