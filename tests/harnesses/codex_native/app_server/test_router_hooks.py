"""Router hooks tests for Codex app server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native.app_server import (
    trust_all_codex_hooks,
    trust_codex_router_hooks,
    trust_plugin_codex_hooks,
)
from tests.harnesses.codex_native._hook_review_support import (
    HOOK_REVIEW_SCREEN,
    ONE_HOOK_REVIEW_SCREEN,
    HookReviewTerminal,
    run_hook_review_mirror_until,
)
from tests.harnesses.codex_native.app_server._support import (
    _CWD,
    _OUR_COMMAND,
    _USER_COMMAND,
    _batchwrite_calls,
    _FakeCodexClient,
    _hook,
    _test_app_server,
)

# --- Subagent-routing hook trust ---------------------------------------
#
# Empirically (codex-cli 0.145.0) ``--dangerously-bypass-hook-trust`` does
# NOT make hooks run under ``codex app-server``: an untrusted routing hook
# stayed silent with the flag and fired only once its
# ``hooks.state.<key>.trusted_hash`` was persisted. The routing hooks
# therefore need their own trust pass; the policy pass filters by module
# and would leave them untrusted (a silent fail-open on the spawn gate).

_ROUTER_GATE_COMMAND = (
    "/venv/bin/python -m omnigent.inner.hook_scripts.codex_router_hook "
    "route-subagent --bridge-dir /b --harness codex-native"
)
_PLUGIN_COMMAND = "bash /home/user/.codex/plugins/refresh/hook.sh"
_PROJECT_COMMAND = "bash /home/user/repo/.codex/guard.sh"


async def test_router_hooks_are_trusted_via_batchwrite() -> None:
    """Untrusted routing hooks are trusted with their currentHash."""
    client = _FakeCodexClient(
        hooks=[
            _hook("gate", _ROUTER_GATE_COMMAND, "untrusted", "sha256:gate"),
        ]
    )
    assert await trust_codex_router_hooks(client.request, cwd=_CWD) == []

    writes = _batchwrite_calls(client)
    assert len(writes) == 1
    edit = writes[0].params["edits"][0]
    assert edit["keyPath"] == "hooks.state"
    assert edit["value"] == {
        "gate": {"trusted_hash": "sha256:gate"},
    }
    assert writes[0].params["reloadUserConfig"] is True


async def test_router_hook_trust_never_touches_user_or_policy_hooks() -> None:
    """Only the routing hooks are trusted by the routing pass."""
    client = _FakeCodexClient(
        hooks=[
            _hook("gate", _ROUTER_GATE_COMMAND, "untrusted", "sha256:gate"),
            _hook("policy", _OUR_COMMAND, "untrusted", "sha256:policy"),
            _hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs"),
        ]
    )
    await trust_codex_router_hooks(client.request, cwd=_CWD)
    assert _batchwrite_calls(client)[0].params["edits"][0]["value"] == {
        "gate": {"trusted_hash": "sha256:gate"}
    }


async def test_router_hook_trust_reports_still_untrusted_without_raising() -> None:
    """A routing-trust failure is reported, never raised (policy must survive)."""
    client = _FakeCodexClient(
        hooks=[_hook("gate", _ROUTER_GATE_COMMAND, "untrusted")], flip_on_trust=False
    )
    assert await trust_codex_router_hooks(client.request, cwd=_CWD) == ["gate"]
    assert len(_batchwrite_calls(client)) == 1


async def test_router_hook_trust_noop_without_routing_hooks() -> None:
    """No routing hooks registered → no write, no failure."""
    client = _FakeCodexClient(hooks=[_hook("policy", _OUR_COMMAND, "trusted")])
    assert await trust_codex_router_hooks(client.request, cwd=_CWD) == []
    assert _batchwrite_calls(client) == []


async def test_already_trusted_router_hooks_skip_batchwrite() -> None:
    """Routing hooks already trusted issue no config write."""
    client = _FakeCodexClient(hooks=[_hook("gate", _ROUTER_GATE_COMMAND, "trusted")])
    assert await trust_codex_router_hooks(client.request, cwd=_CWD) == []
    assert _batchwrite_calls(client) == []


async def test_trust_step_covers_router_hooks_when_routing_armed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The startup trust step trusts the routing hooks alongside the policy hook."""
    from omnigent.inner.codex_executor import CODEX_ROUTER_DIR_ENV_VAR

    client = _FakeCodexClient(
        hooks=[
            _hook("policy", _OUR_COMMAND, "untrusted", "sha256:policy"),
            _hook("gate", _ROUTER_GATE_COMMAND, "untrusted", "sha256:gate"),
        ]
    )

    async def _fake_connect(self: Any) -> None:
        return None

    async def _fake_close(self: Any) -> None:
        return None

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.connect", _fake_connect
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.close", _fake_close
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.request",
        lambda self, method, params: client.request(method, params),
    )

    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", Path(_CWD))
    server.env[CODEX_ROUTER_DIR_ENV_VAR] = str(tmp_path / "bridge")
    server.router_hooks_registered = True
    await server._trust_policy_hooks()

    trusted = {}
    for write in _batchwrite_calls(client):
        trusted.update(write.params["edits"][0]["value"])
    assert set(trusted) == {"policy", "gate"}


async def test_trust_all_codex_hooks_trusts_user_hooks() -> None:
    """
    The runner-owned trust-all pass covers user hooks, not just Omnigent's.

    Codex ignores ``--dangerously-bypass-hook-trust`` for the startup
    review screen on a persistent ``resume``; persisting trust for the
    merged user hooks is what keeps that screen from stranding a resumed
    web session, so this pass must reach hooks the policy trust never does.
    """
    client = _FakeCodexClient(
        hooks=[
            _hook("ours", _OUR_COMMAND, "untrusted", "sha256:ours"),
            _hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs"),
        ]
    )

    assert await trust_all_codex_hooks(client.request, cwd=_CWD) == []

    writes = _batchwrite_calls(client)
    assert len(writes) == 1
    written = writes[0].params["edits"][0]["value"]
    assert written == {
        "ours": {"trusted_hash": "sha256:ours"},
        "theirs": {"trusted_hash": "sha256:theirs"},
    }


async def test_trust_all_codex_hooks_reports_still_untrusted_without_raising() -> None:
    """
    A hash that never flips is returned, not raised.

    The trust-all pass is a UX fix (suppress the review screen), not a
    security gate, so a persistent failure only risks the screen
    reappearing and must never block startup.
    """
    client = _FakeCodexClient(
        hooks=[_hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs")],
        flip_on_trust=False,
    )

    assert await trust_all_codex_hooks(client.request, cwd=_CWD) == ["theirs"]


@pytest.mark.parametrize("retrust_enabled", [True, False])
async def test_hook_review_after_startup_trust_is_answered_only_when_retrust_runs(
    retrust_enabled: bool,
) -> None:
    """
    A hook that lands after startup is trusted before Codex's review gets a card.

    A plugin refresh can list new hooks seconds after the startup trust pass,
    and Codex then raises its review screen. With the re-trust the runner
    answers the review in the terminal and posts no card. Without it the
    same review is mirrored as a card, which is the behaviour the re-trust
    replaces.
    """
    codex = _FakeCodexClient(
        hooks=[_hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs")],
        late_hooks=[
            _hook("plugin", _PLUGIN_COMMAND, "untrusted", "sha256:plugin", source="plugin")
        ],
    )
    assert await trust_all_codex_hooks(codex.request, cwd=_CWD) == []
    codex.reveal_late_hooks()
    terminal = HookReviewTerminal(ONE_HOOK_REVIEW_SCREEN)
    paths: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"action": "accept"})

    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as http:
        await run_hook_review_mirror_until(
            terminal.answered.is_set,
            client=http,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0.01,
            retrust=(
                lambda hook_count: trust_plugin_codex_hooks(
                    codex.request, cwd=_CWD, review_hook_count=hook_count
                )
            )
            if retrust_enabled
            else None,
        )

    cards = [path for path in paths if path.endswith("/native-permission-request")]
    assert len(cards) == (0 if retrust_enabled else 1)
    assert terminal.sent == ["Down", "Enter"]
    if retrust_enabled:
        assert {hook["key"]: hook["trustStatus"] for hook in codex.hooks} == {
            "theirs": "trusted",
            "plugin": "trusted",
        }


def _unsourced_hook(key: str, command: str, current_hash: str) -> dict[str, Any]:
    """A hook from an older Codex whose ``hooks/list`` entry has no ``source`` field."""
    hook = _hook(key, command, "untrusted", current_hash)
    del hook["source"]
    return hook


async def test_mid_session_review_trusts_plugin_hooks_and_cards_project_hooks() -> None:
    """
    A plugin hook that appears mid-session is trusted; a project hook still gets a card.

    Codex reports each hook's source. The re-trust covers only plugin-sourced
    hooks, so the plugin's review is answered without a card, while a project
    hook that the runner must not trust for the user is carded on its own.
    """
    codex = _FakeCodexClient(
        hooks=[_hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs", source="user")],
        late_hooks=[
            _hook("plugin", _PLUGIN_COMMAND, "untrusted", "sha256:plugin", source="plugin"),
            _hook("project", _PROJECT_COMMAND, "untrusted", "sha256:project", source="project"),
            _unsourced_hook("legacy", _PLUGIN_COMMAND, "sha256:legacy"),
        ],
    )
    assert await trust_all_codex_hooks(codex.request, cwd=_CWD) == []
    codex.reveal_late_hooks()
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    cards: list[dict[str, Any]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/native-permission-request"):
            cards.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "accept"})

    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as http:
        await run_hook_review_mirror_until(
            terminal.answered.is_set,
            client=http,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0.01,
            retrust=lambda hook_count: trust_plugin_codex_hooks(
                codex.request, cwd=_CWD, review_hook_count=hook_count
            ),
        )

    assert len(cards) == 1
    assert "about 2 new or changed hooks." in cards[0]["message"]
    assert {hook["key"]: hook["trustStatus"] for hook in codex.hooks} == {
        "theirs": "trusted",
        "plugin": "trusted",
        "project": "untrusted",
        "legacy": "untrusted",
    }
    assert terminal.sent == ["Down", "Enter"]


_LISTED_PLUGIN_HOOK = _hook(
    "plugin", _PLUGIN_COMMAND, "untrusted", "sha256:plugin", source="plugin"
)
_TRUSTED_PLUGIN_HOOK = _hook(
    "plugin", _PLUGIN_COMMAND, "trusted", "sha256:plugin", source="plugin"
)
_KEYLESS_HOOK = {
    key: value
    for key, value in _hook(
        "keyless", _PROJECT_COMMAND, "untrusted", "sha256:keyless", source="project"
    ).items()
    if key != "key"
}
_TRUSTED_KEYLESS_HOOK = {**_KEYLESS_HOOK, "trustStatus": "trusted"}


_REJECT_KEEPS = "reject continues without trusting them."
_MAY_END_UP_TRUSTED = "plugin hooks may end up trusted whatever you choose"


@pytest.mark.parametrize(
    ("listings", "trust_writes", "card_says"),
    [
        pytest.param([{"result": {"data": []}}], 0, _REJECT_KEEPS, id="empty-discovery"),
        pytest.param(
            [{"result": {"data": [{"cwd": "/elsewhere", "hooks": []}]}}],
            0,
            _REJECT_KEEPS,
            id="missing-cwd-entry",
        ),
        pytest.param(
            [{"result": {"data": [{"cwd": _CWD, "hooks": []}]}}], 0, _REJECT_KEEPS, id="no-hooks"
        ),
        pytest.param(
            [
                {"result": {"data": [{"cwd": _CWD, "hooks": [_LISTED_PLUGIN_HOOK]}]}},
                {"result": {"data": [{"cwd": _CWD, "hooks": [_TRUSTED_PLUGIN_HOOK]}]}},
            ],
            0,
            _REJECT_KEEPS,
            id="menu-counts-more-hooks",
        ),
        pytest.param(
            [
                {
                    "result": {
                        "data": [{"cwd": _CWD, "hooks": [_LISTED_PLUGIN_HOOK, _KEYLESS_HOOK]}]
                    }
                },
                {
                    "result": {
                        "data": [
                            {"cwd": _CWD, "hooks": [_TRUSTED_PLUGIN_HOOK, _TRUSTED_KEYLESS_HOOK]}
                        ]
                    }
                },
            ],
            0,
            _REJECT_KEEPS,
            id="keyless-untrusted-hook",
        ),
        pytest.param(
            [None, {"result": {"data": []}}], 1, _MAY_END_UP_TRUSTED, id="missing-verification"
        ),
        pytest.param(
            [None, {"result": {"data": [{"cwd": _CWD, "hooks": [_TRUSTED_PLUGIN_HOOK]}]}}],
            1,
            _MAY_END_UP_TRUSTED,
            id="re-list-drops-a-counted-hook",
        ),
    ],
)
async def test_review_the_listing_cannot_account_for_gets_a_card_not_trust_all(
    listings: list[dict[str, Any] | None], trust_writes: int, card_says: str
) -> None:
    """
    A review whose hooks the listing can't show gets a card, never an automatic Trust all.

    Trust all would also trust the project hook in Codex's menu, so the review
    stays with the person, who declines it here.
    """
    codex = _FakeCodexClient(
        hooks=[
            dict(_LISTED_PLUGIN_HOOK),
            _hook("project", _PROJECT_COMMAND, "untrusted", "sha256:project", source="project"),
        ],
        list_overrides=listings,
    )
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN.replace("3 hooks", "2 hooks"))
    cards: list[dict[str, Any]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/native-permission-request"):
            cards.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "decline"})

    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as http:
        await run_hook_review_mirror_until(
            terminal.answered.is_set,
            client=http,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0.01,
            retrust=lambda hook_count: trust_plugin_codex_hooks(
                codex.request, cwd=_CWD, review_hook_count=hook_count
            ),
        )

    assert len(cards) == 1
    # Once a trust write is sent, the card can't promise that reject trusts nothing.
    assert card_says in cards[0]["message"]
    # Down, Down picks "Continue without trusting"; Trust all would be Down, Enter.
    assert terminal.sent == ["Down", "Down", "Enter"]
    assert len(_batchwrite_calls(codex)) == trust_writes
    assert {hook["key"]: hook["trustStatus"] for hook in codex.hooks}["project"] == "untrusted"


async def test_trust_step_trusts_user_hooks_only_when_trust_all_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    ``trust_all_hooks`` gates whether the startup step trusts user hooks.

    Runner-owned sessions enable it so a resumed web session never faces
    the interactive review screen; interactive CLI sessions leave it off so
    a human at the terminal reviews their own new or changed hooks.
    """

    async def _fake_connect(self: Any) -> None:
        return None

    async def _fake_close(self: Any) -> None:
        return None

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.connect", _fake_connect
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.close", _fake_close
    )

    for trust_all, expected in ((True, {"policy", "theirs"}), (False, {"policy"})):
        client = _FakeCodexClient(
            hooks=[
                _hook("policy", _OUR_COMMAND, "untrusted", "sha256:policy"),
                _hook("theirs", _USER_COMMAND, "untrusted", "sha256:theirs"),
            ]
        )
        monkeypatch.setattr(
            "omnigent.harnesses.codex_native.app_server.CodexAppServerClient.request",
            lambda self, method, params, _c=client: _c.request(method, params),
        )
        server = _test_app_server(
            tmp_path, tmp_path / "codex-home", tmp_path / "bridge", Path(_CWD)
        )
        server.trust_all_hooks = trust_all
        await server._trust_policy_hooks()

        trusted: dict[str, Any] = {}
        for write in _batchwrite_calls(client):
            trusted.update(write.params["edits"][0]["value"])
        assert set(trusted) == expected


async def test_policy_hook_command_runs_python_isolated() -> None:
    """The policy hook command passes ``-I`` before ``-m``.

    Same silent fail-open as the routing hooks: codex runs hooks with the
    session workspace as cwd, so without isolation a workspace containing an
    ``omnigent`` directory shadows the installed package and the policy gate
    dies on an import error codex never reports.
    """
    from omnigent.harnesses.codex_native.app_server import _codex_policy_hook_command

    command = _codex_policy_hook_command(Path("/b"), "/venv/bin/python")
    assert "/venv/bin/python -I -m omnigent.harnesses.codex_native.hook evaluate-policy" in command
