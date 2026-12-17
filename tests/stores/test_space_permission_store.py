"""The space grant defaults for stores that keep none, such as the SQL store."""

from __future__ import annotations

import uuid

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_READ
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.stores.test_permission_store import _minimal_store


def _space() -> str:
    return uuid.uuid4().hex


def test_store_without_space_grants_keeps_spaces_private() -> None:
    methods = {
        "grant_for_space",
        "revoke_for_space",
        "list_for_space",
        "resolve_space_access",
        "list_spaces_shared_with",
        "delete_for_space",
    }
    assert not methods & PermissionStore.__abstractmethods__
    minimal = _minimal_store()
    assert minimal.supports_space_grants is False
    with pytest.raises(OmnigentError) as caught:
        minimal.grant_for_space("alice@example.com", _space(), LEVEL_READ)
    assert caught.value.code == ErrorCode.FORBIDDEN
    assert minimal.resolve_space_access(["alice@example.com"], _space()) is None
    assert minimal.list_spaces_shared_with(["alice@example.com"]) == ([], None)
    assert minimal.delete_for_space(_space()) == 0


def test_the_sql_store_keeps_no_space_grants(db_uri: str) -> None:
    store = SqlAlchemyPermissionStore(db_uri)
    assert store.supports_space_grants is False
    with pytest.raises(OmnigentError) as caught:
        store.grant_for_space("alice@example.com", _space(), LEVEL_READ)
    assert caught.value.code == ErrorCode.FORBIDDEN
