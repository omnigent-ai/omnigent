from contextlib import closing
from dataclasses import replace

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlPolicy, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
from omnigent.server.feature_flags import Feature
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements


@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
def test_update_default_rename_and_noop(
    policy_store: SqlAlchemyPolicyStore, bounded: bool
) -> None:
    store = policy_store
    original = store.create_default("a" * 32, "original", "python", "mod.guard")
    other = store.create_default("b" * 32, "taken", "python", "mod.other")

    with serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()):
        assert store.update_default(original.id, name=original.name) == original
        assert store.get_default(original.id) == original

        with pytest.raises(IntegrityError, match="Duplicate default policy name"):
            store.update_default(original.id, name=other.name, handler="mod.new", enabled=False)
        assert store.get_default(original.id) == original
        assert store.get_default(other.id) == other

        renamed = store.update_default(original.id, name="unique")
        assert renamed is not None and renamed.updated_at is not None
        assert renamed == replace(original, name="unique", updated_at=renamed.updated_at)
        assert store.get_default(original.id) == renamed

        # The next lookup must see the new digest and release the old one.
        with pytest.raises(IntegrityError, match="Duplicate default policy name"):
            store.update_default(other.id, name=renamed.name)
        assert store.update_default(other.id, name=original.name) is not None


@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
def test_update_default_workspace_and_scope(
    policy_store: SqlAlchemyPolicyStore, bounded: bool
) -> None:
    store = policy_store
    ws = current_workspace_id()
    local = store.create_default("a" * 32, "local", "python", "mod.guard")
    session_id = "c" * 32
    session = store.create("b" * 32, session_id, "session", "python", "mod.session")
    with serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()):
        with workspace_scope(ws + 1):
            foreign = store.create_default("d" * 32, "foreign", "python", "mod.other")
            assert store.update_default(local.id, name="foreign") is None

        assert store.update_default("e" * 32, name="local") is None
        assert store.update_default(session.id, name="local") is None
        assert store.get(session.id, session_id) == session
        assert store.get_default(local.id) == local

        renamed = store.update_default(local.id, name=foreign.name)
        assert renamed is not None and renamed.name == foreign.name
        assert store.get_default(local.id) == renamed
        with workspace_scope(ws + 1):
            assert store.get_default(foreign.id) == foreign


@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("collision", [False, True], ids=["sessions-only", "default-at-501"])
def test_update_default_across_name_index_pages(
    policy_store: SqlAlchemyPolicyStore, bounded: bool, collision: bool
) -> None:
    store = policy_store
    engine = store._engine
    original = store.create_default("f" * 32, "original", "python", "mod.guard")
    # Even ids leave a gap for a default immediately after the 500th session.
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlPolicy),
            [
                {
                    "id": f"{2 * i:032x}",
                    "session_id": f"{i:032x}",
                    "scope": encode_policy_scope("session"),
                    "name": "shared",
                    "created_at": 1,
                    "type": encode_policy_type("python"),
                    "handler": "mod.session",
                }
                for i in range(1, 551)
            ],
        )
    if collision:
        conflict = store.create_default(f"{1001:032x}", "shared", "python", "mod.other")

    checks = []

    def capture(_conn, _cursor, sql, params, context, _many):
        if "policies.name_cksum =" in sql and sql.lstrip().upper().startswith("SELECT"):
            compiled = context.compiled.statement.compile(dialect=mysql.dialect())
            checks.append((sql, params, compiled))

    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with (
            serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()),
            recorded_statements(engines=[engine]) as statements,
        ):
            if collision:
                with pytest.raises(IntegrityError, match="Duplicate default policy name"):
                    store.update_default(original.id, name="shared")
            else:
                renamed = store.update_default(original.id, name="shared")
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)

    if collision:
        assert store.get_default(original.id) == original
        assert store.get_default(conflict.id) == conflict
    else:
        assert renamed is not None and renamed.name == "shared"
        assert store.get_default(original.id) == renamed

    # Count the entire transaction, including the target lookup and implicit writes.
    operations = [sql.split()[0].upper() for sql in statements]
    if engine.dialect.name == "sqlite":
        assert operations[:3] == ["PRAGMA", "PRAGMA", "BEGIN"]
        operations = operations[3:]
    assert operations == ["SELECT"] * (3 if bounded else 2) + ([] if collision else ["UPDATE"])
    assert len(checks) == (2 if bounded else 1)
    for page, (sql, params, compiled) in enumerate(checks, start=1):
        assert compiled.string.endswith("LIMIT %s")
        assert compiled.params[compiled.positiontup[-1]] == (500 if bounded else 1)
        if bounded:
            assert "FORCE INDEX (ix_policies_name_cksum)" in compiled.string
            assert "ORDER BY policies.id ASC" in compiled.string
            assert compiled.string.startswith("SELECT policies.id, policies.scope ")
        else:
            assert "FORCE INDEX" not in compiled.string
            assert "policies.scope =" in compiled.string
            assert "policies.id !=" in compiled.string
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
            assert "TEMP B-TREE" not in plan, plan
            if bounded:
                assert "SEARCH policies USING INDEX ix_policies_name_cksum" in plan, plan
                assert params[-2:] == (500, 0)
                if page == 2:
                    assert "id>?" in plan, plan
                    assert bytes(params[-3]) == bytes.fromhex(f"{1000:032x}")

    if not bounded:
        assert all("FORCE INDEX" not in sql for sql in statements)


@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
def test_update_default_d1(monkeypatch: pytest.MonkeyPatch, bounded: bool) -> None:
    import json
    import sqlite3

    import httpx
    import respx
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.stores.policy_store import sqlalchemy_store
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    uri = "cloudflare_d1://acct:token@db"
    probes = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql = body["sql"]
        params = body.get("params") or []
        assert len(params) <= 100, sql
        assert "FORCE INDEX" not in sql
        if sql.lstrip().split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        if sql.lstrip().upper().startswith("SELECT") and "policies.name_cksum =" in sql:
            probes.append(sql)
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        response = _d1_response(columns, cursor.fetchall())
        # The ORM checks D1's affected-row count on flush.
        response["result"][0]["meta"]["changes"] = max(cursor.rowcount, 0)
        return httpx.Response(200, json=response)

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
        serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()),
    ):
        router.post(f"{_D1_BASE}/raw").mock(side_effect=handle)
        engine = sa.create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            SqlPolicy.__table__.create(engine)
            monkeypatch.setattr(sqlalchemy_store, "get_or_create_engine", lambda _uri: engine)
            store = SqlAlchemyPolicyStore(uri)
            # Session policy ids sort before the first default even as D1 base64 text.
            for i in range(1, 551):
                store.create(f"{i:032x}", f"{i:032x}", "shared", "python", "mod.session")
            first = store.create_default("4" * 32, "first", "python", "mod.guard")
            second = store.create_default("8" * 32, "second", "python", "mod.other")

            probes.clear()
            renamed = store.update_default(first.id, name="shared")
            assert renamed is not None and renamed.name == "shared"
            assert store.get_default(first.id) == renamed
            assert len(probes) == (2 if bounded else 1)

            probes.clear()
            with pytest.raises(IntegrityError, match="Duplicate default policy name"):
                store.update_default(second.id, name="shared")
            assert store.get_default(second.id) == second
            assert len(probes) == (2 if bounded else 1)
        finally:
            engine.dispose()
