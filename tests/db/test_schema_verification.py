"""Guard verification-only schema boundaries: cold engines can hide writes from app tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa

from omnigent.server.feature_flags import Feature, FeatureFlags, register_process_feature_flags
from tests._helpers.statements import is_write_statement, recorded_statements


@pytest.mark.parametrize("boundary", ["primary", "conversation", "fts"])
def test_verify_policy_refuses_missing_schema_without_writes(tmp_path, boundary):
    from omnigent.db import utils

    uri = f"sqlite:///{tmp_path / 'missing.db'}"
    engine = utils._create_engine(uri)
    try:
        with (
            recorded_statements(engines=[engine]) as statements,
            pytest.raises(
                RuntimeError,
                match=(
                    r"prepared by an all server; "
                    r"run `omnigent server` once with the default plane"
                ),
            ),
        ):
            if boundary == "primary":
                utils._initialize_or_verify_schema(engine, uri, schema_policy="verify")
            elif boundary == "conversation":
                utils._ensure_conversation_tables(engine, schema_policy="verify")
            else:
                utils.ensure_fts_table(engine, schema_policy="verify")
        assert not any(is_write_statement(statement) for statement in statements)
        assert sa.inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_verify_retry_refuses_missing_schema_without_writes(tmp_path: Path) -> None:
    from omnigent.db import utils

    uri = f"sqlite:///{tmp_path / 'unprepared.db'}"
    with (
        recorded_statements(engines=[sa.Engine]) as statements,
        pytest.raises(RuntimeError, match="This server requires a ready database"),
    ):
        utils.run_migrations_with_retry(uri, schema_policy="verify")
    assert not any(is_write_statement(statement) for statement in statements)


@pytest.mark.parametrize("revision_state", ["matching", "older", "newer"])
def test_project_plane_checks_existing_database_revision(
    tmp_path: Path, revision_state: str
) -> None:
    from omnigent.db import utils

    uri = f"sqlite:///{tmp_path / 'revision.db'}"
    engine = utils._create_engine(uri)
    from alembic.script import ScriptDirectory

    head = utils._get_head_db_revision(uri)
    previous = (
        ScriptDirectory.from_config(utils._build_alembic_config(uri))
        .get_revision(head)
        .down_revision
    )
    assert previous is not None
    revision = (
        head
        if revision_state == "matching"
        else (
            (previous[0] if isinstance(previous, tuple) else previous)
            if revision_state == "older"
            else "newer-than-this-build"
        )
    )
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(64))"))
            conn.execute(sa.text("INSERT INTO alembic_version VALUES (:rev)"), {"rev": revision})
        if revision_state == "matching":
            utils._initialize_or_verify_schema(engine, uri, schema_policy="verify")
        else:
            message = (
                "Upgrade Omnigent"
                if revision_state == "newer"
                else "This server requires a ready database"
            )
            with pytest.raises(RuntimeError, match=message):
                utils._initialize_or_verify_schema(engine, uri, schema_policy="verify")
        assert utils._get_current_db_revision(engine) == revision
        assert sa.inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        engine.dispose()


@pytest.mark.parametrize("boundary", ["primary", "conversation"])
@pytest.mark.parametrize("live_provider", [False, True])
def test_isolation_verification_gate_is_read_on_each_use(
    tmp_path, monkeypatch, boundary, live_provider
):
    # A real SQLite connection supplies the two CockroachDB-specific query results.
    from omnigent.db import utils

    uri = f"sqlite:///{tmp_path / 'isolation.db'}"
    engine = sa.create_engine(uri)
    engine.dialect.name = "cockroachdb"

    def isolation_results(conn, cursor, statement, parameters, context, executemany):
        if statement == "SELECT version()":
            return "SELECT 'CockroachDB CCL v25.2.10'", ()
        if statement == "SHOW transaction_isolation":
            return "SELECT 'serializable'", ()
        return statement, parameters

    scenarios = (
        ("", None, False),
        ("core_hardening", None, True),
        ("-core_hardening", None, False),
        ("", True, True),
        ("core_hardening", False, False),
    )
    if live_provider:
        enabled = False

        class LiveFlags(FeatureFlags):
            def enabled(self, feature: Feature) -> bool:
                return enabled if feature == Feature.CORE_HARDENING else super().enabled(feature)

        register_process_feature_flags(LiveFlags())
        scenarios = (("", None, False), ("", None, True), ("", None, False))

    try:
        with recorded_statements(engines=[engine]) as statements:
            sa.event.listen(engine, "before_cursor_execute", isolation_results, retval=True)
            for features, registered, enabled in scenarios:
                monkeypatch.setenv("OMNIGENT_FEATURES", features)
                if not live_provider:
                    register_process_feature_flags(
                        None
                        if registered is None
                        else FeatureFlags(
                            frozenset({Feature.CORE_HARDENING} if registered else ())
                        )
                    )
                statements.clear()
                message = "requires READ COMMITTED" if enabled else "requires a ready"
                with pytest.raises(RuntimeError, match=message):
                    if boundary == "primary":
                        utils._initialize_or_verify_schema(engine, uri, schema_policy="verify")
                    else:
                        utils._ensure_conversation_tables(engine, schema_policy="verify")
                checks = [
                    sql
                    for sql in statements
                    if sql in {"SELECT version()", "SHOW transaction_isolation"}
                ]
                assert checks == (
                    ["SELECT version()", "SHOW transaction_isolation"] if enabled else []
                )
    finally:
        engine.dispose()
