def test_update_policy_rename_parity_across_pages_and_scopes(policy_store, conversation_store):
    import pytest
    from sqlalchemy.exc import IntegrityError

    from omnigent.db.db_models import SqlPolicy, current_workspace_id, workspace_scope
    from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    session_id = conversation_store.create_conversation().id
    other_session = conversation_store.create_conversation().id
    ws = current_workspace_id()
    # The session index orders by binary UUID, independently of insertion order.
    with policy_store._engine.begin() as conn:
        conn.execute(
            SqlPolicy.__table__.insert(),
            [
                {
                    "id": f"{n:032x}",
                    "session_id": session_id,
                    "scope": encode_policy_scope("session"),
                    "name": f"policy-{n}",
                    "type": encode_policy_type("python"),
                    "handler": "mod.f",
                    "created_at": 1,
                }
                for n in range(250, 0, -1)
            ],
        )
    target = f"{250:032x}"
    default = policy_store.create_default("d" * 32, "default-only", "python", "mod.f")
    other = policy_store.create("e" * 32, other_session, "other-session", "python", "mod.f")
    with workspace_scope(ws + 1):
        foreign = policy_store.create("f" * 32, session_id, "other-workspace", "python", "mod.f")

    for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
        with serving_features(features):
            before = policy_store.get(target, session_id)
            assert before.name == "policy-250"
            for name in ("policy-1", "policy-200", "policy-201", "policy-249"):
                with pytest.raises(IntegrityError, match="Duplicate session policy name") as error:
                    policy_store.update(target, session_id, name=name, enabled=False)
                assert error.value.params == {"name": name}
                assert policy_store.get(target, session_id) == before

            assert policy_store.update(target, other_session, name="unique") is None
            with workspace_scope(ws + 1):
                assert policy_store.update(target, session_id, name="unique") is None
            for name in ("unique", default.name, other.name, foreign.name, before.name):
                updated = policy_store.update(target, session_id, name=name)
                assert updated is not None
                assert (updated.id, updated.name, updated.workspace_id) == (target, name, ws)
                assert updated.updated_at is not None
                assert policy_store.get(target, session_id) == updated
                # A subsequent rename must see the new checksum, even on the last row.
                with pytest.raises(IntegrityError):
                    policy_store.update(f"{1:032x}", session_id, name=name)

            assert policy_store.get_default(default.id) == default
            assert policy_store.get(other.id, other_session) == other
            with workspace_scope(ws + 1):
                assert policy_store.get(foreign.id, session_id) == foreign
                renamed = policy_store.update(foreign.id, session_id, name="policy-201")
                assert renamed is not None and renamed.workspace_id == ws + 1
                foreign = policy_store.update(foreign.id, session_id, name="other-workspace")
                assert foreign is not None and foreign.name == "other-workspace"


def test_update_policy_excludes_normalized_self(policy_store, conversation_store):
    from uuid import UUID

    import pytest
    from sqlalchemy.exc import IntegrityError

    from omnigent.db.db_models import SqlPolicy, current_workspace_id, policy_name_cksum
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    session_id = conversation_store.create_conversation().id
    target = "abcdef01" * 4
    policy_store.create(target, session_id, "original", "python", "mod.f")
    policy_store.create("b" * 32, session_id, "taken", "python", "mod.f")
    for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
        with serving_features(features):
            for spelling in (str(UUID(target)), target.upper(), str(UUID(target)).upper()):
                # A same-name update skips the lookup. Seed a stale digest so only
                # the target matches the requested digest during a real rename.
                with policy_store._engine.begin() as conn:
                    conn.execute(
                        SqlPolicy.__table__.update()
                        .where(
                            SqlPolicy.workspace_id == current_workspace_id(),
                            SqlPolicy.id == target,
                        )
                        .values(name_cksum=policy_name_cksum("renamed"))
                    )
                assert policy_store.get(target, session_id).name == "original"
                renamed = policy_store.update(spelling, session_id, name="renamed")
                assert renamed is not None
                assert (renamed.id, renamed.name) == (target, "renamed")
                with pytest.raises(IntegrityError):
                    policy_store.update(spelling, session_id, name="taken")
                assert policy_store.get(target, session_id) == renamed
                policy_store.update(target, session_id, name="original")


def test_update_policy_sql_budget_and_page_plans(policy_store, db_uri):
    import pytest
    import sqlalchemy as sa
    from sqlalchemy.dialects import mysql

    from omnigent.db.db_models import SqlPolicy
    from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    engine = policy_store._engine
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite statement budget and EXPLAIN QUERY PLAN")
    session_id = "a" * 32
    target = f"{250:032x}"
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlPolicy).values(
                session_id=session_id,
                scope=encode_policy_scope("session"),
                type=encode_policy_type("python"),
                handler="mod.f",
                created_at=1,
            ),
            [{"id": f"{n:032x}", "name": f"policy-{n}"} for n in range(1, 251)],
        )

    reads = []

    def capture(_conn, _cursor, sql, params, context, _many):
        if context.compiled and isinstance(context.compiled.statement, sa.Select):
            compiled = context.compiled.statement.compile(dialect=mysql.dialect())
            reads.append((sql, params, compiled.string))

    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features(set()), recorded_statements(db_uri) as statements:
            assert policy_store.update(target, session_id, name="unique") is not None
        assert [sql.split()[0] for sql in statements] == [
            "PRAGMA",
            "PRAGMA",
            "BEGIN",
            "SELECT",
            "SELECT",
            "UPDATE",
        ]
        assert len(reads) == 2
        assert all("FORCE INDEX" not in sql for sql in statements)
        assert all("FORCE INDEX" not in mysql_sql for _, _, mysql_sql in reads)
        lookup, binds, _ = reads[1]
        assert "policies.name_cksum = ?" in lookup and "policies.id != ?" in lookup
        assert "LIMIT ? OFFSET ?" in lookup and binds[-2:] == (1, 0)

        reads.clear()
        with serving_features(set()), recorded_statements(db_uri) as failed:
            with pytest.raises(sa.exc.IntegrityError, match="Duplicate session policy name"):
                policy_store.update(target, session_id, name="policy-201")
        assert failed == statements[:-1]
        assert reads[1][1][-2:] == (1, 0)
        assert all("FORCE INDEX" not in mysql_sql for _, _, mysql_sql in reads)

        reads.clear()
        with serving_features({Feature.BOUNDED_STORE_READS_P2}):
            assert policy_store.update(target, session_id, name="policy-250") is not None
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)

    assert len(reads) == 3
    assert "FORCE INDEX" not in reads[0][2]
    with engine.connect() as conn:
        for page, (sql, binds, mysql_sql) in enumerate(reads[1:], start=1):
            assert "FORCE INDEX (ix_policies_scope_session)" in mysql_sql
            assert sql.startswith("SELECT policies.id, policies.name_cksum ")
            assert "ORDER BY policies.id ASC" in sql
            assert "LIMIT ? OFFSET ?" in sql and binds[-2:] == (200, 0)
            plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, binds).scalars(3).all()
            assert any("SEARCH policies USING INDEX ix_policies_scope_session" in p for p in plan)
            assert all("TEMP B-TREE" not in p for p in plan)
            if page == 2:
                assert any("id>?" in p for p in plan)
                assert bytes(binds[-3]) == (200).to_bytes(16, "big")


def test_update_policy_d1_rename_parity(monkeypatch):
    import json
    import sqlite3
    from contextlib import ExitStack

    import httpx
    import pytest
    import respx
    import sqlalchemy as sa
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db.db_models import SqlPolicy
    from omnigent.db.utils import _engine_cache
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    page_sizes = []

    def handle(request):
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params") or []
        assert len(params) <= 100
        if sql.lstrip().split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        rows = cursor.fetchall()
        if columns == ["id", "name_cksum"]:
            page_sizes.append(len(rows))
        response = _d1_response(columns, rows)
        if cursor.rowcount >= 0:
            response["result"][0]["meta"]["changes"] = cursor.rowcount
        return httpx.Response(200, json=response)

    with ExitStack() as stack:
        backing = sqlite3.connect(":memory:", isolation_level=None)
        stack.callback(backing.close)
        router = stack.enter_context(respx.mock())
        router.post(f"{_D1_BASE}/raw").mock(side_effect=handle)
        uri = "cloudflare_d1://acct:token@db"
        engine = sa.create_engine(uri)
        stack.callback(engine.dispose)
        assert isinstance(engine.dialect, CloudflareD1Dialect)
        SqlPolicy.__table__.create(engine)
        monkeypatch.setitem(_engine_cache, uri, engine)
        store = SqlAlchemyPolicyStore(uri)
        session_id = "a" * 32
        for n in range(250):
            store.create(f"{n:032x}", session_id, f"policy-{n}", "python", "mod.f")
        # D1 orders the stored base64 strings, which can differ from UUID byte order.
        with engine.connect() as conn:
            ordered = conn.execute(
                sa.select(SqlPolicy.id, SqlPolicy.name).order_by(SqlPolicy.id)
            ).all()
        target, original = ordered[0]
        for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
            with serving_features(features):
                before = store.get(target, session_id)
                assert before.name == original
                for index, sizes in ((199, [200]), (200, [200, 50]), (249, [200, 50])):
                    page_sizes.clear()
                    with pytest.raises(IntegrityError, match="Duplicate session policy name"):
                        store.update(target, session_id, name=ordered[index].name)
                    assert page_sizes == (sizes if features else [])
                    assert store.get(target, session_id) == before
                page_sizes.clear()
                updated = store.update(target, session_id, name="unique")
                assert page_sizes == ([200, 50] if features else [])
                assert updated is not None and updated.name == "unique"
                assert store.get(target, session_id) == updated
                store.update(target, session_id, name=original)
