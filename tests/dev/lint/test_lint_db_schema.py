"""Tests for ``dev/lint/lint_db_schema.py``."""

from __future__ import annotations

import dataclasses
import importlib.util
import re
import sys
import textwrap
from pathlib import Path

import pytest
import sqlalchemy as sa
import yaml
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.dialects.mysql import LONGTEXT, VARBINARY

import dev.lint.lint_db_schema as lint
from dev.lint.lint_reference_policy import git
from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import Uuid16


def _findings(table: sa.Table, *, new_table: bool = False) -> set[tuple[str, str]]:
    return {
        (found.rule, found.item) for found in lint.table_violations(table, new_table=new_table)
    }


def test_clean_table_has_no_findings() -> None:
    table = sa.Table(
        "clean",
        sa.MetaData(),
        sa.Column("workspace_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("payload", BoundedBinary(1024)),
        sa.Column("digest", sa.LargeBinary(32).with_variant(VARBINARY(32), "mysql")),
        sa.Column("updated", sa.TIMESTAMP, server_default=sa.func.now()),
        sa.Index("ix_clean_name", "workspace_id", "name", "id"),
        sa.UniqueConstraint("workspace_id", "name", name="uq_clean_name"),
        # A search index that only PostgreSQL creates takes no primary-key suffix.
        sa.Index("ix_clean_trigram", "name", postgresql_using="gin").ddl_if(dialect="postgresql"),
    )
    assert _findings(table, new_table=True) == set()


def test_column_types_and_sizes() -> None:
    table = sa.Table(
        "typed",
        sa.MetaData(),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("ratio", sa.Float),
        sa.Column("state", sa.Enum("a", "b", name="typed_state")),
        sa.Column("doc", sa.JSON),
        sa.Column("notes", sa.Text),
        sa.Column("blob", sa.LargeBinary),
        sa.Column("unbounded", sa.String),
        sa.Column("wide", sa.String(4096)),
        sa.Column("fits", sa.String(4095)),
        sa.Column("doubled", sa.Integer, sa.Computed("id * 2")),
    )
    assert _findings(table) == {
        ("db-no-float", "ratio"),
        ("db-no-native-enum", "state"),
        ("db-no-json", "doc"),
        ("db-no-text", "notes"),
        ("db-bounded-binary", "blob"),
        ("db-column-size", "unbounded"),
        ("db-column-size", "wide"),
        ("db-no-generated-columns", "doubled"),
    }
    # Multiword type names: MySQL renders NATIONAL VARCHAR (utf8mb3, 3 bytes a
    # character) and PostgreSQL renders DOUBLE PRECISION.
    multiword = sa.Table(
        "multiword",
        sa.MetaData(),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("national", sa.String(64).with_variant(sa.NVARCHAR(10_000), "mysql")),
        sa.Column("national_fits", sa.String(64).with_variant(sa.NVARCHAR(5_000), "mysql")),
        sa.Column("precise", sa.Double()),
    )
    assert _findings(multiword) == {("db-column-size", "national"), ("db-no-float", "precise")}
    # A variant for one engine cannot slip a prohibited type past the rules.
    variants = sa.Table(
        "variants",
        sa.MetaData(),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column(
            "state",
            sa.String(16).with_variant(postgresql.ENUM("a", "b", name="state_enum"), "postgresql"),
        ),
        sa.Column("doc", sa.String(64).with_variant(postgresql.JSONB(), "postgresql")),
        sa.Column("payload", sa.String(64).with_variant(mysql.JSON(), "mysql")),
        sa.Column("ratio", sa.Integer().with_variant(postgresql.DOUBLE_PRECISION(), "postgresql")),
        sa.Column("notes", sa.String(64).with_variant(postgresql.TEXT(), "postgresql")),
        sa.Column("blob", BoundedBinary(100).with_variant(mysql.LONGBLOB(), "mysql")),
    )
    assert _findings(variants) == {
        ("db-no-native-enum", "state"),
        ("db-no-json", "doc"),
        ("db-no-json", "payload"),
        ("db-no-float", "ratio"),
        ("db-no-text", "notes"),
        ("db-bounded-binary", "blob"),
    }


def test_keys_constraints_and_defaults() -> None:
    metadata = sa.MetaData()
    sa.Table("parent", metadata, sa.Column("id", Uuid16(), primary_key=True))
    keyless = sa.Table("keyless", metadata, sa.Column("value", sa.Integer))
    counter = sa.Table("counter", metadata, sa.Column("id", sa.Integer, primary_key=True))
    child = sa.Table(
        "child",
        metadata,
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("parent_id", Uuid16(), sa.ForeignKey("parent.id")),
        sa.Column("count", sa.Integer, server_default="0"),
        sa.Column("born", sa.DateTime, server_default=sa.text("'0000-00-00 00:00:00'")),
    )
    assert _findings(keyless) == {("db-explicit-primary-key", "")}
    assert _findings(counter) == {("db-no-auto-increment", "id")}
    # Defaults are allowed on existing tables, which may need them for old rows; zero dates never.
    assert _findings(child) == {
        ("db-no-foreign-keys", "parent_id"),
        ("db-no-zero-timestamp", "born"),
    }
    assert ("db-no-default-on-new-table", "count") in _findings(child, new_table=True)
    # Generated and identity columns carry their own finding, not a database default.
    generated = sa.Table(
        "generated",
        metadata,
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("doubled", sa.BigInteger, sa.Computed("id * 2")),
    )
    assert _findings(generated, new_table=True) == {
        ("db-no-auto-increment", "id"),
        ("db-no-generated-columns", "doubled"),
    }


def test_indexes() -> None:
    table = sa.Table(
        "indexed",
        sa.MetaData(),
        sa.Column("owner", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("name", sa.String(64)),
        sa.Column("created", sa.BigInteger),
        sa.Column("code", sa.String(32)),
        sa.Index("ix_indexed_created_desc", "owner", sa.desc("created"), "id"),
        sa.Index("ix_indexed_name", "owner", "name"),
        sa.Index("ix_indexed_name_created", "owner", "name", "created", "id"),
        sa.Index("ix_indexed_owner", "owner"),
        sa.UniqueConstraint("code"),
    )
    assert _findings(table) == {
        ("db-no-descending-index", "ix_indexed_created_desc"),
        ("db-index-ends-with-primary-key", "ix_indexed_name"),
        ("db-redundant-index", "ix_indexed_name"),
        ("db-index-ends-with-primary-key", "ix_indexed_owner"),
        ("db-redundant-index", "ix_indexed_owner"),
        ("db-named-index", "code"),
    }
    # A primary-key column indexed by a prefix length is not the full tie-breaker.
    prefixed = sa.Table(
        "prefixed",
        sa.MetaData(),
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(64)),
        sa.Column("title", sa.String(64)),
        sa.Index("ix_prefixed_name", "name", "id", mysql_length={"id": 1}),
        # A prefix on a non-key column leaves the primary key whole.
        sa.Index("ix_prefixed_title", "title", "id", mysql_length={"title": 8}),
    )
    assert _findings(prefixed) == {("db-index-ends-with-primary-key", "ix_prefixed_name")}
    # Every way of writing a descending key part counts as one.
    descending = sa.Table(
        "descending",
        sa.MetaData(),
        sa.Column("owner", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("created", sa.BigInteger),
        sa.Index(
            "ix_descending_ops", "owner", "created", "id", postgresql_ops={"created": "DESC"}
        ),
        sa.Index("ix_descending_text", "owner", sa.text("created desc nulls last"), "id"),
        sa.Index("ix_descending_nulls", "owner", sa.desc("created").nulls_last(), "id"),
        sa.Index("ix_ascending_nulls", "owner", sa.asc("created").nulls_first(), "id"),
    )
    assert {item for rule, item in _findings(descending) if rule == "db-no-descending-index"} == {
        "ix_descending_ops",
        "ix_descending_text",
        "ix_descending_nulls",
    }


def test_index_options_apply_only_to_their_dialect() -> None:
    table = sa.Table(
        "searched",
        sa.MetaData(),
        sa.Column("owner", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("name", sa.String(64)),
        sa.Column("path", sa.String(1000)),
        sa.Column("created", sa.BigInteger),
        # `postgresql_using` does nothing on MySQL, which creates ordinary B-trees here.
        sa.Index("ix_searched_name", "name", postgresql_using="gin"),
        sa.Index("ix_searched_path", "path", "owner", "id", postgresql_using="gin"),
        # Created only on PostgreSQL, where it is an ordinary ordered index.
        sa.Index("ix_searched_created", "owner", sa.desc("created"), "id").ddl_if(
            dialect="postgresql"
        ),
        # The models write directions as text key parts.
        sa.Index("ix_searched_text_desc", "owner", sa.text("created DESC"), "name", "id"),
        sa.Index("ix_searched_text_plain", "owner", sa.text("name"), "created", "id"),
    )
    assert _findings(table) == {
        ("db-index-ends-with-primary-key", "ix_searched_name"),
        ("db-mysql-key-length", "ix_searched_path"),
        ("db-no-descending-index", "ix_searched_created"),
        ("db-no-descending-index", "ix_searched_text_desc"),
    }


def test_mysql_limits() -> None:
    metadata = sa.MetaData()
    long_key = sa.Table("long_key", metadata, sa.Column("path", sa.String(800), primary_key=True))
    wide_row = sa.Table(
        "wide_row",
        metadata,
        sa.Column("id", Uuid16(), primary_key=True),
        *(sa.Column(f"part{index}", BoundedBinary(16_000)) for index in range(5)),
    )
    assert _findings(long_key) == {("db-mysql-key-length", "PRIMARY")}
    assert _findings(wide_row) == {("db-mysql-row-size", "")}


def _migration(revision: str, down: str | None, upgrade: str, downgrade: str = "pass") -> str:
    def body(code: str) -> str:
        return textwrap.indent(textwrap.dedent(code).strip(), "    ")

    return (
        "import sqlalchemy as sa\n"
        "from alembic import op\n\n"
        f"revision = {revision!r}\n"
        f"down_revision = {down!r}\n"
        '_TABLE = "notes"\n\n\n'
        f"def upgrade():\n{body(upgrade)}\n\n\n"
        f"def downgrade():\n{body(downgrade)}\n"
    )


_HISTORY = {
    "a1_create.py": _migration(
        "a1",
        None,
        """
        op.create_table("notes", sa.Column("id", sa.Integer, primary_key=True))
        op.create_index("ix_notes_owner", "notes", ["owner", "id"])
        op.alter_column("notes", "body", new_column_name="body_deprecated")
        op.rename_table("old_notes", "old_notes_deprecated")
        """,
    ),
    "b2_change.py": _migration(
        "b2",
        "a1",
        """
        op.drop_column(_TABLE, "body_deprecated")
        op.drop_column("notes", "title")
        op.drop_table("old_notes_deprecated")
        op.drop_table("drafts")
        with op.batch_alter_table("notes") as batch_op:
            batch_op.add_column(sa.Column("kind_code", sa.SmallInteger()))
            batch_op.drop_column("kind")
            batch_op.alter_column("kind_code", new_column_name="kind")
        op.drop_index("ix_notes_owner", table_name="notes")
        op.create_index("ix_notes_owner", "notes", ["created", "owner", "id"])
        op.drop_constraint("pk_notes", "notes", type_="primary")
        op.create_primary_key("pk_notes", "notes", ["owner", "id"])
        op.create_foreign_key("fk_notes_owner", "notes", "owners", ["owner"], ["id"])
        _install()
        """,
        downgrade='op.drop_column("notes", "created")',
    ),
}
_HISTORY["b2_change.py"] += (
    "\n\ndef _install():\n"
    '    op.execute("CREATE TRIGGER notes_touch AFTER UPDATE ON notes BEGIN SELECT 1; END")\n'
)


def test_migration_rules_use_earlier_migrations_as_history() -> None:
    found = lint.migration_violations(_HISTORY, ["b2_change.py"])
    assert {(item.rule, item.table, item.item) for item in found} == {
        ("db-rename-before-drop", "notes", "title"),
        ("db-rename-before-drop", "drafts", ""),
        ("db-index-changed-in-place", "notes", "ix_notes_owner"),
        ("db-primary-key-change", "notes", ""),
        ("db-no-foreign-keys", "notes", ""),
        ("db-no-stored-procedures", "?", ""),
    }
    assert all(item.path == "b2_change.py" and item.line > 0 for item in found)
    # Unchecked migrations are history only: nothing is reported for them.
    assert lint.migration_violations(_HISTORY, []) == []
    # Recreating an index with columns appended keeps every seek it served.
    appended = {
        **_HISTORY,
        "b2_change.py": _migration(
            "b2",
            "a1",
            """
            op.drop_index("ix_notes_owner", table_name="notes")
            op.create_index("ix_notes_owner", "notes", ["owner", "id", "created"])
            """,
        ),
    }
    assert lint.migration_violations(appended, ["b2_change.py"]) == []


def test_baseline_grandfathers_model_findings_and_asks_to_remove_fixed_ones() -> None:
    model = lint.Violation("db-no-text", "notes", "body", "is TEXT.", "omnigent/db/models.py", 3)
    new = lint.Violation("db-no-float", "notes", "ratio", "is FLOAT.", "omnigent/db/models.py", 4)
    migration = lint.Violation(
        "db-no-text", "notes", "body", "is TEXT.", f"{lint.MIGRATIONS_DIR.as_posix()}/b2.py", 5
    )
    baseline = {
        "existing_tables": ["notes", "dropped"],
        "existing_migrations": ["a1.py", "gone.py"],
        "violations": ["db-no-text notes.body", "db-no-json notes.doc"],
    }
    messages = lint.compare_with_baseline(
        [model, new, migration], baseline, ["notes"], ["a1.py", "b2.py"]
    )
    assert messages[0].startswith("omnigent/db/models.py:4: [db-no-float] notes.ratio")
    assert messages[1].startswith(f"{lint.MIGRATIONS_DIR.as_posix()}/b2.py:5: [db-no-text]")
    assert ["`db-no-json notes.doc`" in messages[2], "`dropped`" in messages[3]] == [True, True]
    assert "`gone.py`" in messages[4]
    assert len(messages) == 5


def _single(upgrade: str, *, helpers: str = "") -> dict[str, str]:
    """A history of one migration after one that creates ``notes``."""
    source = _migration("b2", "a1", upgrade) + (
        f"\n\n{textwrap.dedent(helpers)}" if helpers else ""
    )
    return {
        "a1_create.py": _migration(
            "a1",
            None,
            """
            op.create_table(
                "notes",
                sa.Column("id", sa.Integer, primary_key=True),
                sa.Column("body", sa.String(64)),
                sa.Column("title", sa.String(64)),
                sa.Column("kind", sa.String(16)),
            )
            """,
        ),
        "b2_change.py": source,
    }


def _rules(history: dict[str, str], checked: list[str]) -> set[tuple[str, str, str]]:
    found = lint.migration_violations(history, checked)
    return {(item.rule, item.table, item.item) for item in found}


def test_drop_is_staged_only_for_the_object_that_was_renamed() -> None:
    # Dropping a table and creating another under its name loses the old rows.
    recreated = _single(
        'op.drop_table("notes")\nop.create_table("notes", sa.Column("id", sa.Integer))'
    )
    assert _rules(recreated, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "")}
    # Renaming an unrelated column into the dropped name does not keep its data.
    stolen = _single(
        'op.drop_column("notes", "body")\n'
        'op.alter_column("notes", "title", new_column_name="body")'
    )
    assert _rules(stolen, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "body")}
    # A rename authorizes dropping the renamed table, not a later table with that name.
    history = {
        "a1_create.py": _migration(
            "a1", None, 'op.create_table("notes", sa.Column("id", sa.Integer))'
        ),
        "b2_rename.py": _migration("b2", "a1", 'op.rename_table("notes", "notes_deprecated")'),
        "c3_drop.py": _migration("c3", "b2", 'op.drop_table("notes_deprecated")'),
        "d4_create.py": _migration(
            "d4", "c3", 'op.create_table("notes_deprecated", sa.Column("id", sa.Integer))'
        ),
        "e5_drop.py": _migration("e5", "d4", 'op.drop_table("notes_deprecated")'),
    }
    assert _rules(history, ["c3_drop.py"]) == set()
    assert _rules(history, ["e5_drop.py"]) == {("db-rename-before-drop", "notes_deprecated", "")}
    # A table or column that lives only within one migration may be dropped there.
    scratch = _single(
        'op.create_table("scratch", sa.Column("id", sa.Integer))\n'
        'op.add_column("notes", sa.Column("tmp", sa.Integer))\n'
        'op.drop_column("notes", "tmp")\n'
        'op.drop_table("scratch")'
    )
    assert _rules(scratch, ["b2_change.py"]) == set()
    # Helper parameters are bound to the call's literals, so an unrelated add through
    # the same helper does not make a drop look like cleanup of that column.
    helpers = """
        def _add(table, column):
            op.add_column(table, sa.Column(column, sa.Integer))

        def _drop(table, column):
            op.drop_column(table, column)
        """
    unrelated = _single('_add("notes", "temporary")\n_drop("notes", "body")', helpers=helpers)
    assert _rules(unrelated, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "body")}
    own = _single('_add("notes", "temporary")\n_drop("notes", "temporary")', helpers=helpers)
    assert _rules(own, ["b2_change.py"]) == set()
    # A name the lint can't resolve identifies nothing: its drop is reported, and an
    # add or rename under it authorizes no later drop.
    dynamic = _single(
        """
        for column in ("body", "title"):
            _add("notes", column + "_tmp")
            _drop("notes", column)
        """,
        helpers=helpers,
    )
    assert _rules(dynamic, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "?")}
    history = {
        "a1_create.py": _migration(
            "a1", None, 'op.create_table("notes", sa.Column("id", sa.Integer))'
        ),
        "b2_rename.py": _migration(
            "b2",
            "a1",
            'for name in ("notes_deprecated",):\n    op.rename_table("notes", name)',
        ),
        "c3_drop.py": _migration("c3", "b2", 'op.drop_table("notes_deprecated")'),
    }
    assert _rules(history, ["c3_drop.py"]) == {("db-rename-before-drop", "notes_deprecated", "")}
    # A module-level helper sees module constants, never its caller's locals: this
    # drops `notes` (the module's `_TABLE`), not the `scratch` table made here.
    module_scope = _single(
        '_TABLE = "scratch"\nop.create_table(_TABLE, sa.Column("id", sa.Integer))\n_drop_table()',
        helpers="""
        def _drop_table():
            op.drop_table(_TABLE)
        """,
    )
    assert _rules(module_scope, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "")}
    # A nested helper sees the function that defines it, so this one drops `scratch`;
    # a sibling it calls is followed too.
    nested_scope = _single(
        """
        _TABLE = "scratch"
        op.create_table(_TABLE, sa.Column("id", sa.Integer))

        def _drop_scratch():
            op.drop_table(_TABLE)

        def _cleanup():
            _drop_scratch()
            op.drop_column("notes", "body")

        _cleanup()
        """
    )
    assert _rules(nested_scope, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "body")}
    # A module constant reassigned to something the lint can't read resolves to nothing.
    reassigned = _single("op.drop_table(_LATER)")
    reassigned["b2_change.py"] = reassigned["b2_change.py"].replace(
        '_TABLE = "notes"', '_TABLE = "notes"\n_LATER = "scratch"\n_LATER = _TABLE.upper()'
    )
    assert _rules(reassigned, ["b2_change.py"]) == {("db-rename-before-drop", "?", "")}
    # Raw SQL, `getattr` and aliased operations drop objects too.
    for statement, item in (
        ('op.execute("DROP TABLE IF EXISTS notes")', ""),
        ('op.execute(f"DROP TABLE {_TABLE}")', ""),
        ("op.execute(sa.text('ALTER TABLE \"notes\" DROP COLUMN body'))", "body"),
        ('getattr(op, "drop_table")("notes")', ""),
        ('drop = op.drop_table\ndrop("notes")', ""),
    ):
        assert _rules(_single(statement), ["b2_change.py"]) == {
            ("db-rename-before-drop", "notes", item)
        }, statement
    # Dropping a default, a constraint or an index in SQL drops no column, and SQL text
    # inside a string literal runs nothing.
    harmless = _single(
        'op.execute("ALTER TABLE notes ALTER COLUMN body DROP DEFAULT")\n'
        'op.execute("ALTER TABLE notes ALTER COLUMN body DROP NOT NULL, DROP INDEX ix_x")\n'
        "op.execute(\"SELECT 'DROP TABLE notes'\")"
    )
    assert _rules(harmless, ["b2_change.py"]) == set()
    # Only a rename to a deprecated name retires a column; an ordinary rename does not.
    renamed = {
        "a1_create.py": _single("pass")["a1_create.py"],
        "b2_rename.py": _migration(
            "b2", "a1", 'op.alter_column("notes", "body", new_column_name="text")'
        ),
        "c3_drop.py": _migration("c3", "b2", 'op.drop_column("notes", "text")'),
    }
    assert _rules(renamed, ["c3_drop.py"]) == {("db-rename-before-drop", "notes", "text")}


def test_type_change_swap_is_not_a_destructive_drop() -> None:
    literal = _single(
        """
        op.add_column("notes", sa.Column("kind_code", sa.SmallInteger()))
        op.execute("UPDATE notes SET kind_code = 1")
        with op.batch_alter_table("notes") as batch:
            batch.drop_column("kind")
            batch.alter_column("kind_code", new_column_name="kind")
        """
    )
    assert _rules(literal, ["b2_change.py"]) == set()
    # The shape existing migrations use: a helper whose names are parameters.
    helper = _single(
        '_swap("notes", "kind", "kind_code")',
        helpers="""
        def _swap(table, column, temporary):
            op.add_column(table, sa.Column(temporary, sa.SmallInteger()))
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column)
                batch.alter_column(temporary, new_column_name=column)
        """,
    )
    assert _rules(helper, ["b2_change.py"]) == set()
    # A temporary name built from bound parameters resolves too.
    derived = _single(
        '_swap("notes", "kind")',
        helpers="""
        def _swap(table, column):
            temporary = f"{column}_code"
            op.add_column(table, sa.Column(temporary, sa.SmallInteger()))
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column)
                batch.alter_column(temporary, new_column_name=column)
        """,
    )
    assert _rules(derived, ["b2_change.py"]) == set()
    # A copy renamed into another column's name doesn't make this drop a swap.
    crossed = _single(
        '_swap("notes", "kind", "kind_code", "title")',
        helpers="""
        def _swap(table, column, temporary, target):
            op.add_column(table, sa.Column(temporary, sa.SmallInteger()))
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column)
                batch.alter_column(temporary, new_column_name=target)
        """,
    )
    assert _rules(crossed, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "kind")}
    # Without the added copy, the same rename is not a swap.
    unsupported = _single(
        """
        with op.batch_alter_table("notes") as batch:
            batch.drop_column("kind")
            batch.alter_column("title", new_column_name="kind")
        """
    )
    assert _rules(unsupported, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "kind")}


def test_only_code_that_upgrade_runs_is_checked() -> None:
    history = _single(
        """
        def unused():
            op.drop_table("notes")

        def used():
            op.drop_column("notes", "body")

        used()
        """,
        helpers="""
        def _never_called():
            op.drop_column("notes", "title")
        """,
    )
    assert _rules(history, ["b2_change.py"]) == {("db-rename-before-drop", "notes", "body")}


def test_stored_routines_are_found_only_in_sql_that_runs() -> None:
    history = _single(
        """
        op.execute("SELECT 'CREATE PROCEDURE p()'")
        op.execute("-- CREATE TRIGGER t is not created here\\nSELECT 1")
        op.execute("CREATE " + "PROCEDURE p() SELECT 1")
        op.execute(sa.text("CREATE TRIGGER t AFTER UPDATE ON notes FOR EACH ROW SET @a = 1"))
        name = "e"
        op.get_bind().execute(sa.text(f"CREATE EVENT {name} ON SCHEDULE EVERY 1 DAY DO SELECT 1"))
        _NOTE = "a string that says CREATE FUNCTION but never runs"
        """
    )
    found = lint.migration_violations(history, ["b2_change.py"])
    assert sorted(item.message.split(".")[0] for item in found) == [
        "creates a stored event",
        "creates a stored procedure",
        "creates a stored trigger",
    ]


def test_migration_suppression_goes_on_the_first_line_of_the_statement() -> None:
    upgrade = """
        op.create_table(  # custom-lint: disable=db-no-foreign-keys -- legacy parent link
            "links",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent", sa.Integer, sa.ForeignKey("parents.id")),
        )
        op.create_table(  # custom-lint: disable=db-schema -- reviewed exception
            "more_links",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent", sa.Integer, sa.ForeignKey("parents.id")),
        )
        op.create_table(  # custom-lint: disable=db-no-foreign-keys
            "bare_links",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent", sa.Integer, sa.ForeignKey("parents.id")),
        )
        SPOOF
        # custom-lint: disable-next=db-no-foreign-keys -- reviewed parent link
        op.create_table(
            "next_links",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent", sa.Integer, sa.ForeignKey("parents.id")),
        )
        op.execute(
            "CREATE TRIGGER t AFTER UPDATE ON links FOR EACH ROW SET @a = 1"
        )
        """
    # One statement on one line: a string carrying a marker and its reason, then the
    # real marker comment without one.
    spoof = (
        'op.create_table("custom-lint: disable=db-schema -- in a string", '
        'sa.Column("p", sa.Integer, sa.ForeignKey("parents.id")))'
        "  # custom-lint: disable=db-no-foreign-keys"
    )
    history = _single(upgrade.replace("SPOOF", spoof))
    source = history["b2_change.py"]
    lines = source.splitlines()

    def line_of(text: str) -> int:
        return next(number for number, line in enumerate(lines, 1) if text in line)

    found = lint.migration_violations(history, ["b2_change.py"])
    kept, unexplained = lint.apply_suppressions(found, {"b2_change.py": source})
    assert [(item.rule, item.line) for item in kept] == [
        ("db-no-stored-procedures", line_of("op.execute("))
    ]
    bare = line_of('"bare_links"') - 1  # The create_table line above the name.
    # A reason inside a string literal on the line does not explain the comment's marker.
    spoofed = line_of("in a string")
    assert [message.split(":")[:2] for message in unexplained] == [
        ["b2_change.py", str(bare)],
        ["b2_change.py", str(spoofed)],
    ]


def test_model_suppression_goes_on_the_first_line_of_the_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = textwrap.dedent(
        """\
        import sqlalchemy as sa
        from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


        class Base(DeclarativeBase):
            pass


        class Note(Base):
            __tablename__ = "notes"
            id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
            ratio: Mapped[float] = mapped_column(  # custom-lint: disable=db-no-float -- exact
                sa.Float,
                nullable=False,
            )
            body: Mapped[str] = mapped_column(
                sa.Text,
                nullable=False,
            )
        """
    )
    path = tmp_path / "models_under_test.py"
    path.write_text(source)
    monkeypatch.chdir(tmp_path)
    spec = importlib.util.spec_from_file_location("models_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "models_under_test", module)
    spec.loader.exec_module(module)
    table = module.Note.__table__
    relative, lines = lint._definition_lines(table, module.Note)
    found = [
        dataclasses.replace(item, path=relative, line=lines.get(item.item) or lines[""])
        for item in lint.table_violations(table, new_table=False)
    ]
    kept, unexplained = lint.apply_suppressions(found, {relative: source})
    body_line = source.splitlines().index("    body: Mapped[str] = mapped_column(") + 1
    assert [(item.rule, item.item, item.line) for item in kept] == [
        ("db-no-text", "body", body_line)
    ]
    assert unexplained == []


def test_the_rule_stays_wired_into_lint_and_ci() -> None:
    # Owners review this file, so it pins the wiring that lives in shared files: the
    # rule is registered, the hook runs on a baseline-only change, and CI fails
    # without a merge base instead of skipping the baseline and edit checks.
    from dev.lint import custom_lint

    assert lint.RULE_NAME in {rule.name for rule in custom_lint.RULES}
    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text())
    hook = next(
        hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "custom-lint"
    )
    assert re.search(hook["files"], lint.BASELINE.relative_to(Path.cwd()).as_posix())
    workflow = yaml.safe_load(Path(".github/workflows/lint.yml").read_text())
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    precommit = next(step for step in steps if "pre-commit run" in str(step.get("run", "")))
    assert precommit["env"]["DB_SCHEMA_REQUIRE_BASE"] == "1"
    assert precommit["env"]["DB_SCHEMA_BASE_REF"]


def test_baseline_entries_absent_at_the_merge_base_are_reported() -> None:
    base = {
        "existing_tables": ["notes"],
        "existing_migrations": ["a1.py"],
        "violations": ["db-no-text notes.body", "db-no-json notes.doc"],
    }
    shrunk = {**base, "violations": ["db-no-text notes.body"]}
    assert lint.baseline_growth(shrunk, base) == []
    grown = {
        "existing_tables": ["notes", "drafts"],
        "existing_migrations": ["a1.py", "b2.py"],
        "violations": [*base["violations"], "db-no-float notes.ratio"],
    }
    messages = lint.baseline_growth(grown, base)
    assert [message.split("`")[1:4] for message in messages] == [
        ["drafts", " was added to ", "existing_tables"],
        ["b2.py", " was added to ", "existing_migrations"],
        ["db-no-float notes.ratio", " was added to ", "violations"],
    ]


def test_edit_to_an_existing_migration_reports_only_what_it_adds() -> None:
    path = "b2_change.py"
    base_source = _HISTORY[path]
    # Unrelated edit: the old findings are not reported again.
    edited = base_source.replace("    _install()\n", "    _install()  # adds the touch trigger\n")
    assert edited != base_source
    reworded = {**_HISTORY, path: edited}
    assert lint.edited_migration_violations(reworded, path, base_source) == []
    # A second drop of an unrenamed column is new, even though the file already had one.
    added = base_source.replace(
        '    op.drop_column("notes", "title")\n',
        '    op.drop_column("notes", "title")\n    op.drop_column("notes", "summary")\n',
    )
    found = lint.edited_migration_violations({**_HISTORY, path: added}, path, base_source)
    assert [(item.rule, item.table, item.item) for item in found] == [
        ("db-rename-before-drop", "notes", "summary")
    ]
    # Absent at the merge base: every finding is new.
    assert len(lint.edited_migration_violations(_HISTORY, path, None)) == len(
        lint.migration_violations(_HISTORY, [path])
    )


def test_missing_merge_base_skips_with_a_notice_unless_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / "README.md").write_text("x\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "initial")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(lint.BASE_REF_ENV, "origin/no-such-branch")
    monkeypatch.delenv(lint.REQUIRE_BASE_ENV, raising=False)
    assert lint._base_checks({}, {}, set()) == ([], [])
    assert "not checked" in capsys.readouterr().err
    monkeypatch.setenv(lint.REQUIRE_BASE_ENV, "1")
    messages, found = lint._base_checks({}, {}, set())
    assert found == [] and len(messages) == 1 and "no merge base" in messages[0]


def test_column_type_findings_are_keyed_by_both_engine_types() -> None:
    """Changing a grandfathered column's type on either engine gives it a new key."""

    def keys(column_type: sa.types.TypeEngine[object]) -> set[str]:
        table = sa.Table(
            "notes",
            sa.MetaData(),
            sa.Column("id", Uuid16(), primary_key=True),
            sa.Column("body", column_type),
        )
        return {found.key for found in lint.table_violations(table, new_table=False)}

    assert keys(sa.Text()) == {"db-no-text notes.body mysql=TEXT postgresql=TEXT"}
    assert keys(sa.Text().with_variant(LONGTEXT(), "mysql")) == {
        "db-no-text notes.body mysql=LONGTEXT postgresql=TEXT"
    }
    assert keys(sa.String(4096)) == {
        "db-column-size notes.body mysql=VARCHAR(4096) postgresql=VARCHAR(4096)"
    }
    # Widening only the PostgreSQL definition changes the key as well.
    assert keys(sa.String(4096).with_variant(sa.String(5000), "postgresql")) == {
        "db-column-size notes.body mysql=VARCHAR(4096) postgresql=VARCHAR(5000)"
    }
