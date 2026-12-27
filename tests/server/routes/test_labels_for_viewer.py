"""Unit tests for ``_labels_for_viewer`` label-family collapsing.

Two dynamic-suffix families are stored under indexed/per-user keys but presented
on the wire as one canonical bare key so clients read the same key they write:
per-user pins (``omnigent.pinned.<user>``) and per-repo sandbox workspaces
(``omnigent.sandbox.repo.<index>``). The repo collapse is load-bearing for the
fork dialog, which reads the bare key — without it, forking a session created
after per-repo storage would see no repo and clone an empty sandbox.
"""

from __future__ import annotations

from unittest.mock import patch

from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY, read_managed_repo_workspaces
from omnigent.server.routes._sessions.orchestration import _labels_for_viewer
from omnigent.server.startup_inputs import SENT_AT_LABEL
from omnigent.stores.conversation_store import (
    LOOP_TIMER_LABEL_KEY,
    MUTED_LABEL_KEY,
    PINNED_LABEL_KEY,
    family_pinned_label_key,
    muted_label_key,
    pinned_label_key,
)
from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_PREFIX


def test_collapses_per_repo_labels_to_the_bare_space_joined_key() -> None:
    """Per-index repo labels present as one bare key, ordered, space-joined."""
    labels = {
        f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
        f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
        "kept": "yes",
    }
    viewer = _labels_for_viewer(labels, "alice@example.com")
    assert viewer[MANAGED_REPO_LABEL_KEY] == (
        "https://github.com/org/api#main https://github.com/org/web"
    )
    # The internal per-index keys never reach the wire.
    assert not any(k.startswith(f"{MANAGED_REPO_LABEL_KEY}.") for k in viewer)
    assert viewer["kept"] == "yes"


def test_no_repo_labels_leaves_no_bare_key() -> None:
    """Ordinary sidebar rows need no second scan for repository labels."""
    labels = {
        "kept": "yes",
        f"{MANAGED_REPO_LABEL_KEY}_extra": "other",
        f"{PINNED_LABEL_KEY}_extra": "other",
        f"{MUTED_LABEL_KEY}_extra": "other",
    }
    with patch(
        "omnigent.server.routes._sessions.orchestration.read_managed_repo_workspaces",
        wraps=read_managed_repo_workspaces,
    ) as read_repos:
        viewer = _labels_for_viewer(labels, None)
    read_repos.assert_not_called()
    assert MANAGED_REPO_LABEL_KEY not in viewer
    assert viewer == labels
    assert viewer is not labels


def test_internal_keys_stay_hidden_when_collapsing_legacy_repos() -> None:
    labels = {
        "kept": "yes",
        PINNED_LABEL_KEY: "stale",
        MUTED_LABEL_KEY: "stale",
        family_pinned_label_key(None): "123",
        LOOP_TIMER_LABEL_KEY: "timer",
        SENT_AT_LABEL: "sent",
        f"{PROFILE_LABEL_PREFIX}name": "profile",
        MANAGED_REPO_LABEL_KEY: "first  second",
        f"{MANAGED_REPO_LABEL_KEY}.invalid": "ignored",
    }
    assert _labels_for_viewer(labels, None) == {
        "kept": "yes",
        MANAGED_REPO_LABEL_KEY: "first second",
    }


def test_still_collapses_the_pin_family() -> None:
    """The added repo collapse doesn't regress the per-user pin collapse."""
    labels = {
        pinned_label_key("alice@example.com"): "1721760000000",
        pinned_label_key("bob@example.com"): "1721760001000",
    }
    viewer = _labels_for_viewer(labels, "alice@example.com")
    # This viewer's pin surfaces as the canonical bare key; others' don't leak.
    assert viewer.get("omnigent.pinned") == "1721760000000"
    assert not any(k.startswith("omnigent.pinned.") for k in viewer)


def test_collapses_the_mute_family_to_the_viewers_own_mute() -> None:
    """Only this viewer's mute surfaces, as the bare key; another user's never leaks."""
    labels = {muted_label_key("bob@example.com"): "1"}
    assert _labels_for_viewer(labels, "alice@example.com") == {}
    labels[muted_label_key("alice@example.com")] = "1"
    assert _labels_for_viewer(labels, "alice@example.com") == {"omnigent.muted": "1"}
