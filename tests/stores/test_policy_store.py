def test_create_default_name_is_unique_only_within_workspace(policy_store):
    import pytest
    from sqlalchemy.exc import IntegrityError

    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    ws = current_workspace_id()
    for index, features in enumerate((set(), {Feature.BOUNDED_STORE_READS_P2})):
        name = f"guard-{index}"
        with serving_features(features):
            with workspace_scope(ws + 1):
                other = policy_store.create_default(f"{index + 1:032x}", name, "python", "mod.f")
                assert other.workspace_id == ws + 1
                with pytest.raises(IntegrityError, match="Duplicate default policy name"):
                    policy_store.create_default("f" * 32, name, "python", "mod.g")

            local = policy_store.create_default(
                f"{index + 3:032x}", name, "python", "mod.g", enabled=False
            )
            assert (local.workspace_id, local.name, local.scope, local.session_id) == (
                ws,
                name,
                "default",
                None,
            )
            rejected_id = f"{index + 5:032x}"
            with pytest.raises(IntegrityError, match="Duplicate default policy name") as error:
                policy_store.create_default(rejected_id, name, "python", "mod.h")
            assert error.value.params == {"name": name}
            assert policy_store.get_default(rejected_id) is None
            assert policy_store.get_default(local.id) == local
            assert policy_store.get_default(other.id) is None
            with workspace_scope(ws + 1):
                assert policy_store.get_default(other.id) == other
                assert policy_store.get_default(local.id) is None


def test_create_default_checks_second_page_and_preserves_off_sql_budget(policy_store):
    import pytest
    import sqlalchemy as sa
    from sqlalchemy.dialects import mysql
    from sqlalchemy.exc import IntegrityError

    from omnigent.db.db_models import SqlPolicy
    from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    engine = policy_store._engine
    name = "shared"
    # Even IDs leave room for a default immediately after the 500th session policy.
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlPolicy).values(
                name=name,
                scope=encode_policy_scope("session"),
                type=encode_policy_type("python"),
                handler="mod.f",
                created_at=1,
            ),
            [{"id": f"{2 * i:032x}", "session_id": f"{i:032x}"} for i in range(1, 551)],
        )

    reads = []

    def capture(_conn, _cursor, sql, params, context, _many):
        if context.compiled is not None and isinstance(context.compiled.statement, sa.Select):
            assert len(reads) < 4, "Name check did not advance past the first page"
            compiled = context.compiled.statement.compile(dialect=mysql.dialect())
            reads.append((sql, params, compiled))

    default_id = f"{1001:032x}"
    for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
        reads.clear()
        sa.event.listen(engine, "before_cursor_execute", capture)
        try:
            with serving_features(features):
                with recorded_statements(engines=[engine]) as success:
                    created = policy_store.create_default(default_id, name, "python", "mod.g")
                with recorded_statements(engines=[engine]) as duplicate:
                    with pytest.raises(IntegrityError, match="Duplicate default policy name"):
                        policy_store.create_default("f" * 32, name, "python", "mod.h")
        finally:
            sa.event.remove(engine, "before_cursor_execute", capture)

        assert created.id == default_id
        assert created.name == name
        assert policy_store.list_defaults() == [created]
        expected_reads = 2 if features else 1
        for statements, writes in ((success, ["INSERT"]), (duplicate, [])):
            verbs = [stmt.split()[0].upper() for stmt in statements]
            setup = ["PRAGMA", "PRAGMA", "BEGIN"] if engine.dialect.name == "sqlite" else []
            assert verbs == setup + ["SELECT"] * expected_reads + writes
            if not features:
                assert all("FORCE INDEX" not in stmt.upper() for stmt in statements)

        assert len(reads) == 2 * expected_reads
        for page, (sql, params, compiled) in enumerate(reads):
            mysql_sql = compiled.string
            assert mysql_sql.endswith("LIMIT %s")
            assert compiled.params[compiled.positiontup[-1]] == (500 if features else 1)
            if not features:
                assert "FORCE INDEX" not in mysql_sql
                assert "policies.scope = %s" in mysql_sql
                if engine.dialect.name == "sqlite":
                    assert params[-2:] == (1, 0)
                continue

            assert "FORCE INDEX (ix_policies_name_cksum)" in mysql_sql
            assert "ORDER BY policies.id ASC" in mysql_sql
            if engine.dialect.name == "sqlite":
                assert params[-2:] == (500, 0)
                if page % 2:
                    assert bytes(params[-3]) == bytes.fromhex(f"{1000:032x}")
                with engine.connect() as conn:
                    plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
                details = " ".join(row[-1] for row in plan)
                assert "SEARCH policies USING INDEX ix_policies_name_cksum" in details
                assert "TEMP B-TREE" not in details.upper()
        assert policy_store.delete_default(default_id)


def test_create_default_d1_pages_within_bind_limit(monkeypatch):
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import pytest
    import respx
    import sqlalchemy as sa
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db.db_models import SqlPolicy
    from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
    from omnigent.db.utils import _engine_cache
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    uri = "cloudflare_d1://acct:token@db"
    page_sizes = []

    def handle(request):
        body = json.loads(request.content)
        sql = body["sql"]
        params = body.get("params") or []
        assert len(params) <= 100
        verb = sql.split()[0].upper()
        if verb in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        rows = cursor.fetchall()
        if verb == "SELECT" and "name_cksum =" in sql:
            page_sizes.append(len(rows))
            assert len(page_sizes) <= 4, "D1 name check did not advance past the first page"
        response = _d1_response(columns, rows)
        if cursor.rowcount >= 0:
            response["result"][0]["meta"]["changes"] = cursor.rowcount
        return httpx.Response(200, json=response)

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as mock,
    ):
        mock.post(f"{_D1_BASE}/raw").mock(side_effect=handle)
        engine = sa.create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            SqlPolicy.__table__.create(engine)
            monkeypatch.setitem(_engine_cache, uri, engine)
            store = SqlAlchemyPolicyStore(uri)
            with engine.begin() as conn:
                conn.execute(
                    sa.insert(SqlPolicy).values(
                        name="shared",
                        scope=encode_policy_scope("session"),
                        type=encode_policy_type("python"),
                        handler="mod.f",
                        created_at=1,
                    ),
                    [{"id": f"{i:032x}", "session_id": f"{i:032x}"} for i in range(1, 551)],
                )

            # The D1 dialect encodes IDs as base64. This ID sorts after every session copy.
            for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
                page_sizes.clear()
                with serving_features(features):
                    created = store.create_default("5" * 32, "shared", "python", "mod.g")
                    with pytest.raises(IntegrityError, match="Duplicate default policy name"):
                        store.create_default("6" * 32, "shared", "python", "mod.h")
                assert page_sizes == ([500, 50, 500, 51] if features else [0, 1])
                assert store.list_defaults() == [created]
                assert store.delete_default(created.id)
        finally:
            engine.dispose()
