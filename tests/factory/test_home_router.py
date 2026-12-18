"""The router session a project's Home space routes its actions to, and what refuses it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.factory.home_router import home_space_router_session
from omnigent.factory.project_settings import HOME_SPACE_SETTING
from omnigent.stores.project_store import FACTORY_CONFIG_KEY

PROJECT = "3f2a0000-0000-4000-8000-000000000001"
SPACE = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
OTHER_SPACE = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
OWNER = "owner@example.com"
ROUTER = "9007199254740993"


def _project(
    *,
    user_id: str = OWNER,
    home: str | None = SPACE,
    enabled: bool = True,
) -> SimpleNamespace:
    settings: dict[str, Any] = {"enabled": enabled}
    if home is not None:
        settings[HOME_SPACE_SETTING] = home
    return SimpleNamespace(id=PROJECT, user_id=user_id, config={FACTORY_CONFIG_KEY: settings})


def _factory(
    project: SimpleNamespace | None = None,
    *,
    active: bool = True,
    shared: bool = False,
    router: str | None = ROUTER,
) -> SimpleNamespace:
    calls: list[str] = []

    def live_router_session(found: SimpleNamespace) -> SimpleNamespace | None:
        calls.append("router")
        return None if router is None else SimpleNamespace(id=router)

    def has_other_editors(found: SimpleNamespace) -> bool:
        calls.append("editors")
        return shared

    return SimpleNamespace(
        enabled_for=lambda _owner: active,
        project=lambda _project_id: project,
        project_active=lambda _project: active,
        project_has_other_editors=has_other_editors,
        live_router_session=live_router_session,
        calls=calls,
    )


def test_the_home_space_routes_to_the_live_router_session() -> None:
    factory = _factory(_project())
    assert home_space_router_session(factory, PROJECT, SPACE, OWNER) == ROUTER


@pytest.mark.parametrize(
    ("factory", "project_id", "space_id", "viewer"),
    [
        pytest.param(_factory(None), PROJECT, SPACE, OWNER, id="project not found"),
        pytest.param(_factory(_project()), "not-a-project", SPACE, OWNER, id="malformed project"),
        pytest.param(
            _factory(_project(user_id="other@example.com")), PROJECT, SPACE, OWNER, id="not owner"
        ),
        pytest.param(_factory(_project(), active=False), PROJECT, SPACE, OWNER, id="factory off"),
        pytest.param(_factory(_project(home=None)), PROJECT, SPACE, OWNER, id="no home space"),
        pytest.param(
            _factory(_project(home=OTHER_SPACE)), PROJECT, SPACE, OWNER, id="another home space"
        ),
        pytest.param(
            _factory(_project(), shared=True), PROJECT, SPACE, OWNER, id="project shares input"
        ),
        pytest.param(
            _factory(_project(), router=None), PROJECT, SPACE, OWNER, id="no live router"
        ),
    ],
)
def test_each_failed_check_leaves_the_action_on_today_s_routing(
    factory: SimpleNamespace, project_id: str, space_id: str, viewer: str
) -> None:
    assert home_space_router_session(factory, project_id, space_id, viewer) is None


def test_a_viewer_without_factory_reads_no_project() -> None:
    factory = _factory(_project(), active=False)
    assert home_space_router_session(factory, PROJECT, SPACE, OWNER) is None
    assert factory.calls == []


def test_the_check_order_stops_before_reading_the_router() -> None:
    # A project that is not the viewer's, or not Home-linked to this space, never reads its
    # grants or its router session.
    not_owner = _factory(_project(user_id="other@example.com"))
    home_elsewhere = _factory(_project(home=OTHER_SPACE))
    assert home_space_router_session(not_owner, PROJECT, SPACE, OWNER) is None
    assert home_space_router_session(home_elsewhere, PROJECT, SPACE, OWNER) is None
    assert not_owner.calls == []
    assert home_elsewhere.calls == []
