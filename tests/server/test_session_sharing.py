"""Unit tests for the grant policy in :mod:`omnigent.server.session_sharing`.

The share route's HTTP behaviour is covered by
``tests/server/routes/test_sessions_sharing_mode.py``. These tests pin each check
at the helper layer, using plain ``app.state`` stand-ins.
"""

from __future__ import annotations

import contextlib
import re
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import session_sharing
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    SharingMode,
)
from omnigent.server.session_sharing import (
    LEVEL_SPACE_TEMPLATE,
    SPACE_EXTRA_READ_ONLY_LEVELS,
    drop_disallowed_continuation_grants,
    require_public_grant_allowed,
    require_sharing_mode_allows_grant,
)
from omnigent.server.sharing_settings import PublicSharingMaxLevel

ALL_LEVELS = (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE)
READ_ONLY_MODES = (SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY)
HOME_OR_ROOT_WORKSPACES = ("/", "/root", "/home/alice")
ORDINARY_WORKSPACE = "/home/alice/project"


def _state(
    mode: SharingMode = SharingMode.ON,
    *,
    public: bool = True,
    ceiling: PublicSharingMaxLevel = PublicSharingMaxLevel.READ,
) -> Any:
    """An ``app.state`` stand-in carrying the live policy callables."""
    return SimpleNamespace(
        sharing_mode=lambda: mode,
        public_sharing=lambda: public,
        public_sharing_max_level=lambda: ceiling,
    )


def _check_mode(state: Any, level: int, workspace: str | None = ORDINARY_WORKSPACE) -> None:
    require_sharing_mode_allows_grant(state, level=level, load_workspace=lambda: workspace)


@pytest.mark.parametrize("level", ALL_LEVELS)
def test_off_refuses_every_level(level: int) -> None:
    with pytest.raises(OmnigentError, match="Sharing has been disabled") as refused:
        _check_mode(_state(SharingMode.OFF), level)
    assert refused.value.code == ErrorCode.FORBIDDEN


@pytest.mark.parametrize("level", ALL_LEVELS)
def test_on_allows_every_level_even_in_a_home_workspace(level: int) -> None:
    _check_mode(_state(SharingMode.ON), level, workspace="/")


@pytest.mark.parametrize("mode", READ_ONLY_MODES)
def test_read_only_modes_allow_read(mode: SharingMode) -> None:
    _check_mode(_state(mode), LEVEL_READ)


@pytest.mark.parametrize("mode", READ_ONLY_MODES)
@pytest.mark.parametrize("level", [LEVEL_EDIT, LEVEL_MANAGE])
def test_read_only_modes_cap_grants_at_read(mode: SharingMode, level: int) -> None:
    with pytest.raises(OmnigentError, match="limited to read-only access") as refused:
        _check_mode(_state(mode), level)
    assert refused.value.code == ErrorCode.FORBIDDEN


@pytest.mark.parametrize("workspace", HOME_OR_ROOT_WORKSPACES)
def test_restricted_refuses_home_or_root_workspace_even_for_read(workspace: str) -> None:
    with pytest.raises(OmnigentError, match="cannot be shared") as refused:
        _check_mode(_state(SharingMode.RESTRICTED_READ_ONLY), LEVEL_READ, workspace)
    assert refused.value.code == ErrorCode.FORBIDDEN


def test_restricted_workspace_check_runs_before_read_only_cap() -> None:
    with pytest.raises(OmnigentError, match="cannot be shared"):
        _check_mode(_state(SharingMode.RESTRICTED_READ_ONLY), LEVEL_EDIT, "/home/alice")


@pytest.mark.parametrize("workspace", [ORDINARY_WORKSPACE, None])
def test_restricted_allows_read_in_ordinary_or_unknown_workspace(workspace: str | None) -> None:
    # An unknown working directory is not treated as home or root, matching the share route.
    state = _state(SharingMode.RESTRICTED_READ_ONLY)
    _check_mode(state, LEVEL_READ, workspace)
    with pytest.raises(OmnigentError, match="limited to read-only access"):
        _check_mode(state, LEVEL_EDIT, workspace)


@pytest.mark.parametrize("workspace", [None, ""])
def test_restricted_can_refuse_an_unknown_workspace(workspace: str | None) -> None:
    with pytest.raises(OmnigentError, match="no known working directory") as refused:
        require_sharing_mode_allows_grant(
            _state(SharingMode.RESTRICTED_READ_ONLY),
            level=LEVEL_READ,
            load_workspace=lambda: workspace,
            allow_unknown_workspace=False,
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    # Only the restricted mode looks at the workspace.
    for mode in (SharingMode.ON, SharingMode.READ_ONLY):
        require_sharing_mode_allows_grant(
            _state(mode),
            level=LEVEL_READ,
            load_workspace=lambda: workspace,
            allow_unknown_workspace=False,
        )


@pytest.mark.parametrize(
    "mode,expected_loads",
    [
        (SharingMode.ON, 0),
        (SharingMode.READ_ONLY, 0),
        (SharingMode.OFF, 0),
        (SharingMode.RESTRICTED_READ_ONLY, 1),
    ],
)
def test_workspace_is_loaded_only_under_restricted_mode(
    mode: SharingMode, expected_loads: int
) -> None:
    loads: list[bool] = []

    def load_workspace() -> str:
        loads.append(True)
        return ORDINARY_WORKSPACE

    with contextlib.suppress(OmnigentError):
        require_sharing_mode_allows_grant(
            _state(mode), level=LEVEL_READ, load_workspace=load_workspace
        )
    assert len(loads) == expected_loads


def test_read_only_levels_constant_is_the_overlay_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    # Read-only modes accept comment grants as well as read grants.
    assert frozenset({LEVEL_READ, LEVEL_COMMENT}) == session_sharing.READ_ONLY_MODE_LEVELS
    # A downstream deployment widens read-only modes by patching this constant.
    monkeypatch.setattr(
        session_sharing, "READ_ONLY_MODE_LEVELS", frozenset({LEVEL_READ, LEVEL_EDIT})
    )
    _check_mode(_state(SharingMode.READ_ONLY), LEVEL_EDIT)
    with pytest.raises(OmnigentError, match="limited to read-only access"):
        _check_mode(_state(SharingMode.READ_ONLY), LEVEL_MANAGE)


@pytest.mark.parametrize("level", ALL_LEVELS)
def test_public_kill_switch_refuses_every_level(level: int) -> None:
    state = _state(public=False, ceiling=PublicSharingMaxLevel.EDIT)
    with pytest.raises(OmnigentError, match="Public access has been disabled") as refused:
        require_public_grant_allowed(state, level=level)
    assert refused.value.code == ErrorCode.FORBIDDEN


def test_public_kill_switch_is_checked_before_the_ceiling() -> None:
    # MANAGE is also above the READ ceiling, but the kill switch's message wins.
    with pytest.raises(OmnigentError, match="Public access has been disabled") as refused:
        require_public_grant_allowed(_state(public=False), level=LEVEL_MANAGE)
    assert refused.value.code == ErrorCode.FORBIDDEN


def test_public_read_is_allowed_when_enabled() -> None:
    require_public_grant_allowed(_state(), level=LEVEL_READ)


@pytest.mark.parametrize(
    "ceiling,level",
    [
        (PublicSharingMaxLevel.READ, LEVEL_EDIT),
        (PublicSharingMaxLevel.READ, LEVEL_MANAGE),
        (PublicSharingMaxLevel.EDIT, LEVEL_MANAGE),
    ],
)
def test_public_ceiling_refuses_levels_above_it(
    ceiling: PublicSharingMaxLevel, level: int
) -> None:
    expected = f"Public access is limited to {ceiling.value} (level {ceiling.level})"
    with pytest.raises(OmnigentError, match=re.escape(expected)) as refused:
        require_public_grant_allowed(_state(ceiling=ceiling), level=level)
    assert refused.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT])
def test_public_edit_ceiling_allows_up_to_edit(level: int) -> None:
    require_public_grant_allowed(_state(ceiling=PublicSharingMaxLevel.EDIT), level=level)


def test_hand_built_state_defaults_to_on_and_public_read() -> None:
    state = SimpleNamespace()
    _check_mode(state, LEVEL_EDIT)
    require_public_grant_allowed(state, level=LEVEL_READ)
    with pytest.raises(OmnigentError, match=re.escape("limited to read (level 1)")) as refused:
        require_public_grant_allowed(state, level=LEVEL_EDIT)
    assert refused.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("mode", READ_ONLY_MODES)
def test_read_only_modes_refuse_template_use_unless_the_caller_allows_it(
    mode: SharingMode,
) -> None:
    # Sessions, automations and workflows keep the read-only default, so level 0 stays refused.
    with pytest.raises(OmnigentError, match="read-only access"):
        _check_mode(_state(mode), LEVEL_SPACE_TEMPLATE)
    require_sharing_mode_allows_grant(
        _state(mode),
        level=LEVEL_SPACE_TEMPLATE,
        load_workspace=lambda: ORDINARY_WORKSPACE,
        also_read_only=SPACE_EXTRA_READ_ONLY_LEVELS,
    )
    with pytest.raises(OmnigentError, match="read-only access"):
        require_sharing_mode_allows_grant(
            _state(mode),
            level=LEVEL_EDIT,
            load_workspace=lambda: ORDINARY_WORKSPACE,
            also_read_only=SPACE_EXTRA_READ_ONLY_LEVELS,
        )


# ── Continuation grant recheck ──────────────────────────────────────────────

_CONTINUATION_GRANTS = {
    "owner@example.com": LEVEL_OWNER,
    "reader@example.com": LEVEL_READ,
    "editor@example.com": LEVEL_EDIT,
    "manager@example.com": LEVEL_MANAGE,
    RESERVED_USER_PUBLIC: LEVEL_READ,
}


def _kept_continuation_grants(
    state: Any,
    grants: dict[str, int] | None = None,
    *,
    workspace: str | None = ORDINARY_WORKSPACE,
) -> dict[str, int]:
    return drop_disallowed_continuation_grants(
        state,
        _CONTINUATION_GRANTS if grants is None else grants,
        load_workspace=lambda: workspace,
    )


def test_continuation_sharing_on_keeps_every_grant() -> None:
    assert _kept_continuation_grants(_state()) == _CONTINUATION_GRANTS


def test_continuation_sharing_off_keeps_only_owner() -> None:
    assert _kept_continuation_grants(_state(SharingMode.OFF)) == {
        "owner@example.com": LEVEL_OWNER,
    }


@pytest.mark.parametrize("mode", READ_ONLY_MODES)
def test_continuation_read_only_modes_keep_owner_and_read_only(mode: SharingMode) -> None:
    assert _kept_continuation_grants(_state(mode)) == {
        "owner@example.com": LEVEL_OWNER,
        "reader@example.com": LEVEL_READ,
        RESERVED_USER_PUBLIC: LEVEL_READ,
    }


@pytest.mark.parametrize("workspace", HOME_OR_ROOT_WORKSPACES)
def test_continuation_restricted_mode_drops_all_non_owner_on_home_or_root(
    workspace: str,
) -> None:
    assert _kept_continuation_grants(
        _state(SharingMode.RESTRICTED_READ_ONLY), workspace=workspace
    ) == {"owner@example.com": LEVEL_OWNER}


def test_continuation_read_only_ignores_home_workspace() -> None:
    kept = _kept_continuation_grants(_state(SharingMode.READ_ONLY), workspace="/home/alice")
    assert kept["reader@example.com"] == LEVEL_READ


def test_continuation_restricted_mode_keeps_read_for_unknown_workspace() -> None:
    kept = _kept_continuation_grants(_state(SharingMode.RESTRICTED_READ_ONLY), workspace=None)
    assert kept == {
        "owner@example.com": LEVEL_OWNER,
        "reader@example.com": LEVEL_READ,
        RESERVED_USER_PUBLIC: LEVEL_READ,
    }


def test_continuation_public_switch_off_drops_only_public_grant() -> None:
    kept = _kept_continuation_grants(_state(public=False))
    assert kept == {
        name: level for name, level in _CONTINUATION_GRANTS.items() if name != RESERVED_USER_PUBLIC
    }


def test_continuation_public_ceiling_drops_public_grant_above_ceiling() -> None:
    grants = {"owner@example.com": LEVEL_OWNER, RESERVED_USER_PUBLIC: LEVEL_EDIT}
    assert _kept_continuation_grants(_state(ceiling=PublicSharingMaxLevel.READ), grants) == {
        "owner@example.com": LEVEL_OWNER,
    }
    assert _kept_continuation_grants(_state(ceiling=PublicSharingMaxLevel.EDIT), grants) == grants


@pytest.mark.parametrize("public_spelling", ["__PUBLIC__", " __public__ ", "  __Public__  "])
def test_continuation_public_spelling_variants_hit_public_gate(public_spelling: str) -> None:
    """Case and outer-whitespace variants of __public__ cannot bypass public_sharing or ceiling."""
    read_grants = {
        "owner@example.com": LEVEL_OWNER,
        "reader@example.com": LEVEL_READ,
        public_spelling: LEVEL_READ,
    }
    assert _kept_continuation_grants(_state(public=False), read_grants) == {
        "owner@example.com": LEVEL_OWNER,
        "reader@example.com": LEVEL_READ,
    }
    edit_grants = {"owner@example.com": LEVEL_OWNER, public_spelling: LEVEL_EDIT}
    assert _kept_continuation_grants(_state(ceiling=PublicSharingMaxLevel.READ), edit_grants) == {
        "owner@example.com": LEVEL_OWNER,
    }
    assert (
        _kept_continuation_grants(_state(ceiling=PublicSharingMaxLevel.EDIT), edit_grants)
        == edit_grants
    )


@pytest.mark.parametrize("comment_sharing", [False, True])
def test_continuation_copies_comment_grants_only_while_comment_sharing_is_on(
    comment_sharing: bool,
) -> None:
    """Off, a continuation writes no comment grant, as the share route refuses one."""
    reads = 0

    def read_comment_sharing() -> bool:
        nonlocal reads
        reads += 1
        return comment_sharing

    state = _state()
    state.comment_sharing = read_comment_sharing
    grants = {
        "owner@example.com": LEVEL_OWNER,
        "reviewer@example.com": LEVEL_COMMENT,
        "second-reviewer@example.com": LEVEL_COMMENT,
        "reader@example.com": LEVEL_READ,
    }
    kept = _kept_continuation_grants(state, grants)
    if comment_sharing:
        assert kept == grants
    else:
        assert kept == {"owner@example.com": LEVEL_OWNER, "reader@example.com": LEVEL_READ}
    assert reads == 1


def test_continuation_hand_built_state_defaults_to_allowing_grants() -> None:
    grants = {"owner@example.com": LEVEL_OWNER, "reader@example.com": LEVEL_READ}
    assert (
        drop_disallowed_continuation_grants(SimpleNamespace(), grants, load_workspace=lambda: None)
        == grants
    )


def test_continuation_policy_is_evaluated_at_most_once_per_continuation() -> None:
    """With 50 grants, each policy callable and load_workspace runs at most once."""
    counts = {"mode": 0, "public": 0, "ceiling": 0, "workspace": 0}

    def read_mode() -> SharingMode:
        counts["mode"] += 1
        return SharingMode.RESTRICTED_READ_ONLY

    def read_public() -> bool:
        counts["public"] += 1
        return True

    def read_ceiling() -> PublicSharingMaxLevel:
        counts["ceiling"] += 1
        return PublicSharingMaxLevel.READ

    def read_workspace() -> str:
        counts["workspace"] += 1
        return ORDINARY_WORKSPACE

    state = SimpleNamespace(
        sharing_mode=read_mode,
        public_sharing=read_public,
        public_sharing_max_level=read_ceiling,
    )
    grants: dict[str, int] = {"owner@example.com": LEVEL_OWNER, RESERVED_USER_PUBLIC: LEVEL_READ}
    for index in range(50):
        grants[f"user-{index}@example.com"] = LEVEL_READ if index % 2 == 0 else LEVEL_EDIT

    kept = drop_disallowed_continuation_grants(state, grants, load_workspace=read_workspace)

    expected_kept = {
        "owner@example.com": LEVEL_OWNER,
        RESERVED_USER_PUBLIC: LEVEL_READ,
        **{f"user-{index}@example.com": LEVEL_READ for index in range(0, 50, 2)},
    }
    assert counts == {"mode": 1, "public": 1, "ceiling": 1, "workspace": 1}
    assert kept == expected_kept

    # Owner-only session skips every policy evaluation altogether.
    owner_only_counts = {"mode": 0, "public": 0, "ceiling": 0, "workspace": 0}
    kept_owner_only = drop_disallowed_continuation_grants(
        SimpleNamespace(
            sharing_mode=lambda: (
                owner_only_counts.__setitem__("mode", owner_only_counts["mode"] + 1)
                or SharingMode.OFF
            ),
            public_sharing=lambda: (
                owner_only_counts.__setitem__("public", owner_only_counts["public"] + 1) or False
            ),
            public_sharing_max_level=lambda: (
                owner_only_counts.__setitem__("ceiling", owner_only_counts["ceiling"] + 1)
                or PublicSharingMaxLevel.READ
            ),
        ),
        {"owner@example.com": LEVEL_OWNER},
        load_workspace=lambda: (
            owner_only_counts.__setitem__("workspace", owner_only_counts["workspace"] + 1) or "/"
        ),
    )
    assert kept_owner_only == {"owner@example.com": LEVEL_OWNER}
    assert owner_only_counts == {"mode": 0, "public": 0, "ceiling": 0, "workspace": 0}
