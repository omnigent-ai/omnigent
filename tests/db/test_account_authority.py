"""Account generations fence shared authority checks and Factory identity access."""

import uuid
from contextlib import ExitStack

import pytest
from sqlalchemy.orm import Session

from omnigent.db.account_authority import (
    account_authority_scope,
    account_checks_scope,
    require_active_account,
    target_account_scope,
)
from omnigent.db.db_models import SqlUser, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


@pytest.mark.parametrize("source", ["actor", "target", "related", "argument"])
@pytest.mark.parametrize("state", ["active", "deleted", "replaced", "missing"])
def test_external_auth_still_validates_saved_generations(db_uri, source, state):
    engine = get_or_create_engine(db_uri)
    generation = "a" * 32
    with Session(engine) as session:
        if state != "missing":
            session.add(
                SqlUser(
                    workspace_id=0,
                    id="alice",
                    account_generation="b" * 32 if state == "replaced" else generation,
                    deleted_at=1 if state == "deleted" else None,
                )
            )
            session.commit()
        with ExitStack() as scopes:
            scopes.enter_context(account_checks_scope(False))
            kwargs = {}
            if source == "actor":
                scopes.enter_context(account_authority_scope("alice", generation))
            elif source == "target":
                scopes.enter_context(target_account_scope("alice", generation))
            elif source == "related":
                kwargs["related_accounts"] = {"alice": generation}
            else:
                kwargs["generation"] = generation
            if state == "active":
                assert require_active_account(session, "alice", **kwargs) == generation
            else:
                with pytest.raises(OmnigentError) as error:
                    require_active_account(session, "alice", **kwargs)
                expected = ErrorCode.CONFLICT if source == "target" else ErrorCode.UNAUTHORIZED
                assert error.value.code == expected


def test_generation_checks_respect_workspace(db_uri):
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(SqlUser(workspace_id=1, id="alice", account_generation="a" * 32))
        session.add(SqlUser(workspace_id=2, id="alice", account_generation="b" * 32))
        session.commit()
        with account_checks_scope(False), workspace_scope(2):
            with pytest.raises(OmnigentError) as error:
                require_active_account(session, "alice", generation="a" * 32)
            assert error.value.code == ErrorCode.UNAUTHORIZED


@pytest.mark.parametrize("operation", ["get_lead", "create", "update", "delete"])
def test_revoked_account_cannot_read_or_change_factory_identities(db_uri, operation):
    accounts = SqlAlchemyAccountStore(db_uri)
    actor = accounts.create_user_with_password("alice", "original-password-hash")
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    project_id = uuid.uuid4().hex
    with account_authority_scope(actor.id, actor.account_generation):
        SqlAlchemyProjectStore(db_uri).create(project_id, "Project", actor.id)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=actor.id, changes={"enabled": True}
        )
        targets = {}
        if operation in {"update", "delete"}:
            for name in ("Control", "Revoked"):
                targets[name] = identities.create_identity(
                    project_id, actor_user_id=actor.id, name=name, instructions="Original"
                )

        def call(name):
            if operation == "get_lead":
                return identities.get_lead(project_id, actor_user_id=actor.id)
            if operation == "create":
                return identities.create_identity(project_id, actor_user_id=actor.id, name=name)
            if operation == "update":
                return identities.update_identity(
                    project_id,
                    targets[name].id,
                    actor_user_id=actor.id,
                    instructions="Changed",
                )
            return identities.delete_identity(project_id, targets[name].id, actor_user_id=actor.id)

        control = call("Control")
        if operation == "get_lead":
            assert control.is_lead
        elif operation == "create":
            assert control.name == "Control"
        elif operation == "update":
            assert control.instructions == "Changed"
        else:
            assert control is True
            assert identities.get_identity(project_id, targets["Control"].id) is None

        before = identities.list_identities(project_id).items
        generation = accounts.update_password(
            actor.id, "replacement-password-hash", revoke_sessions=True
        )
        assert generation is not None and generation != actor.account_generation
        with pytest.raises(OmnigentError, match=r"^account authority has been revoked$") as error:
            call("Revoked")
        assert error.value.code == ErrorCode.UNAUTHORIZED
        assert identities.list_identities(project_id).items == before
