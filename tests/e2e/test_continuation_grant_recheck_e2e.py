"""Real-server E2E: session continuations recheck live sharing policy per copied grant.

Starts a real ``omnigent`` server subprocess (header auth, multi-user permission
store, admin ``PUT /v1/sharing``) and a real ``omnigent`` host daemon, creates
host-bound ``claude-sdk`` sessions, shares them, tightens the server's sharing
policy live via ``PUT /v1/sharing``, and triggers real ``/clear`` and ``/rewind``
continuations.

Each symptom is asserted in its own test function over one shared server+host
fixture so an early failure never hides another:
- ``read_only`` + ``public_sharing=False`` keeps allowed Read and drops Edit,
  Manage, and ``__public__`` (source grants stay untouched).
- ``restricted_read_only`` drops all non-owner grants on a home workspace while
  keeping Read on a project subdirectory.
- ``sharing_mode="off"`` copies no non-owner grants while keeping owner access.
- ``/rewind`` applies the same per-grant recheck.
- ``sharing_mode="on"`` + ``public_sharing=True`` preserves full grant copy and
  ordinary ``PUT /v1/sessions/{id}/permissions`` sharing (positive control).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server

_LEVEL_READ = 1
_LEVEL_EDIT = 2
_LEVEL_MANAGE = 3
_LEVEL_OWNER = 4
_PUBLIC = "__public__"

_ADMIN = "admin@example.test"
_READER = "reader@example.test"
_EDITOR = "editor@example.test"
_MANAGER = "manager@example.test"
_STRANGER = "stranger@example.test"
_EXTRA = "extra@example.test"


@dataclass(frozen=True)
class _Env:
    base_url: str
    host_id: str
    agent_id: str
    workspace: Path
    owner: httpx.Client
    admin: httpx.Client
    reader: httpx.Client
    editor: httpx.Client
    manager: httpx.Client
    stranger: httpx.Client


def _as(base_url: str, email: str | None = None) -> httpx.Client:
    """Return an HTTP client authenticated as *email* (or headerless ``local``)."""
    headers = {"X-Forwarded-Email": email} if email is not None else {}
    return httpx.Client(base_url=base_url, headers=headers, trust_env=False, timeout=60.0)


def _agent_id_by_name(client: httpx.Client, name: str) -> str:
    resp = client.get("/v1/agents", params={"limit": 100, "order": "asc"})
    assert resp.status_code == 200, resp.text
    for agent in resp.json().get("data", []):
        if agent.get("name") == name:
            return str(agent["id"])
    raise AssertionError(f"Agent {name!r} not found in /v1/agents")


def _create_sdk_session(
    env: _Env,
    *,
    workspace: str | Path | None = None,
    initial_items: list[dict[str, Any]] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "agent_id": env.agent_id,
        "host_id": env.host_id,
        "workspace": str(env.workspace if workspace is None else workspace),
        "initial_items": initial_items if initial_items is not None else [],
    }
    resp = env.owner.post("/v1/sessions", json=payload)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _grant(owner: httpx.Client, session_id: str, grantee: str, level: int) -> None:
    resp = owner.put(
        f"/v1/sessions/{session_id}/permissions",
        json={"user_id": grantee, "level": level},
    )
    assert resp.status_code == 200, (
        f"grant {grantee}={level} failed: {resp.status_code} {resp.text}"
    )


def _grants_map(owner: httpx.Client, session_id: str) -> dict[str, int]:
    resp = owner.get(f"/v1/sessions/{session_id}/permissions")
    assert resp.status_code == 200, resp.text
    return {row["user_id"]: row["level"] for row in resp.json()["permissions"]}


def _set_sharing(
    admin: httpx.Client,
    *,
    sharing_mode: str,
    public_sharing: bool,
) -> None:
    resp = admin.put(
        "/v1/sharing",
        json={"sharing_mode": sharing_mode, "public_sharing": public_sharing},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sharing_mode"] == sharing_mode, body
    assert body["public_sharing_enabled"] is public_sharing, body


def _clear_session(owner: httpx.Client, session_id: str) -> str:
    resp = owner.post(f"/v1/sessions/{session_id}/events", json={"type": "clear", "data": {}})
    assert resp.status_code == 202, f"/clear failed: {resp.status_code} {resp.text}"
    return str(resp.json()["session_id"])


def _rewind_session(owner: httpx.Client, session_id: str, item_id: str) -> str:
    resp = owner.post(f"/v1/sessions/{session_id}/rewind", json={"item_id": item_id})
    assert resp.status_code == 200, f"/rewind failed: {resp.status_code} {resp.text}"
    return str(resp.json()["session_id"])


@pytest.fixture(scope="module")
def continuation_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Env]:
    """One real server subprocess + real host daemon shared across the module's cases."""
    root = tmp_path_factory.mktemp("continuation_grants_e2e")
    admins_path = root / "admins.txt"
    admins_path.write_text(f"{_ADMIN}\n", encoding="utf-8")
    workspace = root / "project-workspace"
    workspace.mkdir()
    agent_yaml = root / "continuation_sdk_agent.yaml"
    agent_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "continuation-sdk-agent",
                "prompt": "You are a terse assistant.",
                "executor": {
                    "harness": "claude-sdk",
                    "model": "claude-sonnet-4-20250514",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    server_env = {
        "OMNIGENT_ADMIN_LIST_PATH": str(admins_path),
        "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "0",
    }
    with (
        isolated_local_server(
            root / "server", env=server_env, extra_args=["--agent", str(agent_yaml)]
        ) as base_url,
        _as(base_url) as owner,
        _as(base_url, _ADMIN) as admin,
        _as(base_url, _READER) as reader,
        _as(base_url, _EDITOR) as editor,
        _as(base_url, _MANAGER) as manager,
        _as(base_url, _STRANGER) as stranger,
        isolated_host(root / "host", base_url) as host,
    ):
        host.wait_online(owner, timeout=45.0, poll_interval=0.2, require_readiness=False)
        agent_id = _agent_id_by_name(owner, "continuation-sdk-agent")
        me_resp = admin.get("/v1/me")
        assert me_resp.status_code == 200 and me_resp.json().get("is_admin") is True, me_resp.text
        yield _Env(
            base_url=base_url,
            host_id=host.host_id,
            agent_id=agent_id,
            workspace=workspace,
            owner=owner,
            admin=admin,
            reader=reader,
            editor=editor,
            manager=manager,
            stranger=stranger,
        )


def test_clear_read_only_and_public_off_keeps_only_allowed_grants(continuation_env: _Env) -> None:
    """Under read_only + public_sharing=False, /clear keeps Read and drops Edit/Manage/Public."""
    _set_sharing(continuation_env.admin, sharing_mode="on", public_sharing=True)
    source_id = _create_sdk_session(continuation_env)
    _grant(continuation_env.owner, source_id, _READER, _LEVEL_READ)
    _grant(continuation_env.owner, source_id, _EDITOR, _LEVEL_EDIT)
    _grant(continuation_env.owner, source_id, _MANAGER, _LEVEL_MANAGE)
    _grant(continuation_env.owner, source_id, _PUBLIC, _LEVEL_READ)

    # Positive control: every grantee can reach the source before policy tightens.
    for client in (
        continuation_env.owner,
        continuation_env.reader,
        continuation_env.editor,
        continuation_env.manager,
        continuation_env.stranger,
    ):
        assert client.get(f"/v1/sessions/{source_id}").status_code == 200

    _set_sharing(continuation_env.admin, sharing_mode="read_only", public_sharing=False)
    continued_id = _clear_session(continuation_env.owner, source_id)

    assert _grants_map(continuation_env.owner, continued_id) == {
        "local": _LEVEL_OWNER,
        _READER: _LEVEL_READ,
    }
    assert continuation_env.owner.get(f"/v1/sessions/{continued_id}").status_code == 200
    assert continuation_env.reader.get(f"/v1/sessions/{continued_id}").status_code == 200
    assert continuation_env.editor.get(f"/v1/sessions/{continued_id}").status_code == 404
    assert continuation_env.manager.get(f"/v1/sessions/{continued_id}").status_code == 404
    assert continuation_env.stranger.get(f"/v1/sessions/{continued_id}").status_code == 404

    # Source session grants stay intact.
    assert _grants_map(continuation_env.owner, source_id) == {
        "local": _LEVEL_OWNER,
        _READER: _LEVEL_READ,
        _EDITOR: _LEVEL_EDIT,
        _MANAGER: _LEVEL_MANAGE,
        _PUBLIC: _LEVEL_READ,
    }


def test_clear_restricted_read_only_drops_root_workspace_grants(continuation_env: _Env) -> None:
    """Under restricted_read_only, /clear drops grants on '/' and keeps Read on a project dir."""
    _set_sharing(continuation_env.admin, sharing_mode="on", public_sharing=True)
    root_source = _create_sdk_session(continuation_env, workspace="/")
    _grant(continuation_env.owner, root_source, _READER, _LEVEL_READ)

    project_source = _create_sdk_session(continuation_env, workspace=continuation_env.workspace)
    _grant(continuation_env.owner, project_source, _READER, _LEVEL_READ)
    _grant(continuation_env.owner, project_source, _EDITOR, _LEVEL_EDIT)

    _set_sharing(continuation_env.admin, sharing_mode="restricted_read_only", public_sharing=True)
    root_continued = _clear_session(continuation_env.owner, root_source)
    project_continued = _clear_session(continuation_env.owner, project_source)

    assert _grants_map(continuation_env.owner, root_continued) == {"local": _LEVEL_OWNER}
    assert continuation_env.owner.get(f"/v1/sessions/{root_continued}").status_code == 200
    assert continuation_env.reader.get(f"/v1/sessions/{root_continued}").status_code == 404

    assert _grants_map(continuation_env.owner, project_continued) == {
        "local": _LEVEL_OWNER,
        _READER: _LEVEL_READ,
    }
    assert continuation_env.reader.get(f"/v1/sessions/{project_continued}").status_code == 200
    assert continuation_env.editor.get(f"/v1/sessions/{project_continued}").status_code == 404


def test_clear_sharing_off_copies_no_non_owner_grants(continuation_env: _Env) -> None:
    """With sharing_mode="off", /clear drops all non-owner grants while keeping owner access."""
    _set_sharing(continuation_env.admin, sharing_mode="on", public_sharing=True)
    source_id = _create_sdk_session(continuation_env)
    _grant(continuation_env.owner, source_id, _READER, _LEVEL_READ)
    _grant(continuation_env.owner, source_id, _PUBLIC, _LEVEL_READ)

    _set_sharing(continuation_env.admin, sharing_mode="off", public_sharing=True)
    continued_id = _clear_session(continuation_env.owner, source_id)

    assert _grants_map(continuation_env.owner, continued_id) == {"local": _LEVEL_OWNER}
    assert continuation_env.owner.get(f"/v1/sessions/{continued_id}").status_code == 200
    assert continuation_env.reader.get(f"/v1/sessions/{continued_id}").status_code == 404
    assert continuation_env.stranger.get(f"/v1/sessions/{continued_id}").status_code == 404


def test_rewind_rechecks_sharing_policy_per_copied_grant(continuation_env: _Env) -> None:
    """/rewind routes through the same continuation grant filter as /clear."""
    _set_sharing(continuation_env.admin, sharing_mode="on", public_sharing=True)
    source_id = _create_sdk_session(
        continuation_env,
        initial_items=[
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "first prompt"}],
                },
            },
            {
                "type": "message",
                "data": {
                    "role": "assistant",
                    "agent": "continuation-sdk-agent",
                    "content": [{"type": "output_text", "text": "first reply"}],
                },
            },
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "second prompt"}],
                },
            },
        ],
    )
    items_resp = continuation_env.owner.get(f"/v1/sessions/{source_id}/items")
    assert items_resp.status_code == 200, items_resp.text
    user_items = [
        item
        for item in items_resp.json()["data"]
        if item.get("type") == "message"
        and (item.get("data", {}).get("role") == "user" or item.get("role") == "user")
    ]
    assert len(user_items) == 2, items_resp.json()
    rewind_item_id = str(user_items[1]["id"])

    _grant(continuation_env.owner, source_id, _READER, _LEVEL_READ)
    _grant(continuation_env.owner, source_id, _EDITOR, _LEVEL_EDIT)

    _set_sharing(continuation_env.admin, sharing_mode="read_only", public_sharing=True)
    rewound_id = _rewind_session(continuation_env.owner, source_id, rewind_item_id)

    assert _grants_map(continuation_env.owner, rewound_id) == {
        "local": _LEVEL_OWNER,
        _READER: _LEVEL_READ,
    }
    assert continuation_env.owner.get(f"/v1/sessions/{rewound_id}").status_code == 200
    assert continuation_env.reader.get(f"/v1/sessions/{rewound_id}").status_code == 200
    assert continuation_env.editor.get(f"/v1/sessions/{rewound_id}").status_code == 404


def test_clear_sharing_on_preserves_grants_and_ordinary_sharing(continuation_env: _Env) -> None:
    """Positive control: with sharing on, /clear copies all grants and ordinary sharing works."""
    _set_sharing(continuation_env.admin, sharing_mode="on", public_sharing=True)
    source_id = _create_sdk_session(continuation_env)
    _grant(continuation_env.owner, source_id, _READER, _LEVEL_READ)
    _grant(continuation_env.owner, source_id, _EDITOR, _LEVEL_EDIT)
    _grant(continuation_env.owner, source_id, _PUBLIC, _LEVEL_READ)

    continued_id = _clear_session(continuation_env.owner, source_id)
    assert _grants_map(continuation_env.owner, continued_id) == {
        "local": _LEVEL_OWNER,
        _READER: _LEVEL_READ,
        _EDITOR: _LEVEL_EDIT,
        _PUBLIC: _LEVEL_READ,
    }
    _grant(continuation_env.owner, continued_id, _EXTRA, _LEVEL_EDIT)
    assert _grants_map(continuation_env.owner, continued_id)[_EXTRA] == _LEVEL_EDIT
