"""A share reaches the account that signs in under the grantee's canonical name.

Accounts sign-in trims and lowercases the username, so a grantee typed as
``Alice`` or `` alice `` must reach the user who signs in as ``alice``.
"""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.stores.permission_store import MAX_GRANTEE_ID_CHARS
from tests.server.test_account_revocation import (  # noqa: F401
    _create_schedule,
    create_session,
    setup_app,
)

_GRANTEE_SPELLINGS = ["alice", "Alice", " alice "]


@pytest.mark.parametrize("grantee", _GRANTEE_SPELLINGS)
def test_session_share_can_be_revoked_by_the_returned_id(setup_app, grantee):  # noqa: F811
    admin, alice, _, _ = setup_app
    session_id = create_session(admin).json()["session_id"]
    path = f"/v1/sessions/{session_id}/permissions"
    shared = admin.put(path, json={"user_id": grantee, "level": LEVEL_READ})
    assert shared.status_code == 200, shared.text
    assert alice.get("/auth/me").json()["id"] == "alice"
    assert alice.get(f"/v1/sessions/{session_id}").status_code == 200

    revoked = admin.delete(f"{path}/{shared.json()['user_id']}")
    assert revoked.status_code == 204, revoked.text
    assert alice.get(f"/v1/sessions/{session_id}").status_code == 404


@pytest.mark.parametrize("setup_app", [True], indirect=True)
@pytest.mark.parametrize("grantee", _GRANTEE_SPELLINGS)
def test_automation_share_can_be_revoked_by_the_returned_id(setup_app, grantee):  # noqa: F811
    admin, alice, _, _ = setup_app
    task_id = _create_schedule(admin)
    path = f"/v1/scheduled-tasks/{task_id}/permissions"
    shared = admin.put(path, json={"user_id": grantee, "level": LEVEL_READ})
    assert shared.status_code == 200, shared.text
    listed = alice.get("/v1/scheduled-tasks/shared")
    assert listed.status_code == 200, listed.text
    assert [task["id"] for task in listed.json()["scheduled_tasks"]] == [task_id]

    revoked = admin.delete(f"{path}/{shared.json()['user_id']}")
    assert revoked.status_code == 204, revoked.text
    assert alice.get("/v1/scheduled-tasks/shared").json()["scheduled_tasks"] == []


@pytest.mark.parametrize("setup_app", [True], indirect=True)
def test_automation_share_preserves_case_sensitive_store_alias(setup_app, monkeypatch):  # noqa: F811
    admin, alice, stores, _ = setup_app
    task_id = _create_schedule(admin)

    def resolve_alias(grants):
        [(grantee, level)] = grants
        if grantee != "Reviewers":
            raise OmnigentError("Unknown principal", code=ErrorCode.INVALID_INPUT)
        return [("alice", level)]

    monkeypatch.setattr(stores["permission_store"], "validate_grants", resolve_alias)
    shared = admin.put(
        f"/v1/scheduled-tasks/{task_id}/permissions",
        json={"user_id": "Reviewers", "level": LEVEL_READ},
    )
    assert shared.status_code == 200, shared.text
    assert shared.json()["user_id"] == "alice"
    listed = alice.get("/v1/scheduled-tasks/shared")
    assert [task["id"] for task in listed.json()["scheduled_tasks"]] == [task_id]


def _share_with_a_legacy_spelling(app, legacy_id: str, alice_level: int) -> str:
    admin, _, stores, _ = app
    session_id = create_session(admin).json()["session_id"]
    path = f"/v1/sessions/{session_id}/permissions"
    stores["permission_store"].ensure_user(legacy_id)
    stores["permission_store"].grant(legacy_id, session_id, LEVEL_READ)
    assert admin.put(path, json={"user_id": "alice", "level": alice_level}).status_code == 200
    return path


@pytest.mark.parametrize(
    ("caller", "alice_level", "legacy_id"),
    [
        ("admin", LEVEL_READ, "Alice"),
        ("admin", LEVEL_READ, "Admin"),
        ("alice", LEVEL_MANAGE, "Alice"),
    ],
)
def test_session_revoke_removes_a_legacy_mixed_case_grant_as_given(
    setup_app,  # noqa: F811
    caller,
    alice_level,
    legacy_id,
):
    admin, alice, _, _ = setup_app
    path = _share_with_a_legacy_spelling(setup_app, legacy_id, alice_level)
    client = {"admin": admin, "alice": alice}[caller]
    for _ in range(2):
        revoked = client.delete(f"{path}/{legacy_id}")
        assert revoked.status_code == 204, revoked.text
        listed = admin.get(path).json()["permissions"]
        assert sorted(grant["user_id"] for grant in listed) == ["admin", "alice"]


def test_read_only_grantee_cannot_revoke_a_legacy_grant_in_another_spelling(setup_app):  # noqa: F811
    admin, alice, _, _ = setup_app
    path = _share_with_a_legacy_spelling(setup_app, "Alice", LEVEL_READ)
    assert alice.delete(f"{path}/Alice").status_code == 403
    listed = admin.get(path).json()["permissions"]
    assert sorted(grant["user_id"] for grant in listed) == ["Alice", "admin", "alice"]


@pytest.mark.parametrize("setup_app", [True], indirect=True)
def test_automation_revoke_removes_a_legacy_mixed_case_grant_as_given(setup_app):  # noqa: F811
    admin, _, stores, _ = setup_app
    task_id = _create_schedule(admin)
    path = f"/v1/scheduled-tasks/{task_id}/permissions"
    assert admin.put(path, json={"user_id": "alice", "level": LEVEL_READ}).status_code == 200
    store = stores["permission_store"]
    store.ensure_user("Alice")
    store.grant_for_scheduled_task("Alice", task_id, LEVEL_READ)

    for _ in range(2):
        revoked = admin.delete(f"{path}/Alice")
        assert revoked.status_code == 204, revoked.text
        listed = admin.get(path).json()["permissions"]
        assert [grant["user_id"] for grant in listed] == ["alice"]


@pytest.mark.parametrize(
    ("target", "setup_app"), [("session", False), ("automation", True)], indirect=["setup_app"]
)
def test_share_rejects_overlong_canonical_grantee_before_writing(setup_app, target):  # noqa: F811
    admin, _, stores, _ = setup_app
    if target == "session":
        session_id = create_session(admin).json()["session_id"]
        path = f"/v1/sessions/{session_id}/permissions"
    else:
        path = f"/v1/scheduled-tasks/{_create_schedule(admin)}/permissions"
    before = admin.get(path).json()["permissions"]
    grantee = "\u0130" * MAX_GRANTEE_ID_CHARS
    rejected = admin.put(path, json={"user_id": grantee, "level": LEVEL_READ})
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["code"] == "invalid_input"
    assert stores["permission_store"].get_user(grantee.lower()) is None
    assert admin.get(path).json()["permissions"] == before


@pytest.mark.parametrize("grantee", [RESERVED_USER_PUBLIC.upper(), f" {RESERVED_USER_PUBLIC} "])
def test_session_public_share_requires_the_exact_grantee_id(setup_app, grantee):  # noqa: F811
    admin, _, _, _ = setup_app
    session_id = create_session(admin).json()["session_id"]
    path = f"/v1/sessions/{session_id}/permissions"
    rejected = admin.put(path, json={"user_id": grantee, "level": LEVEL_READ})
    assert rejected.status_code == 400, rejected.text
    assert [grant["user_id"] for grant in admin.get(path).json()["permissions"]] == ["admin"]
