"""Tests for ``dev/lint/lint_db_schema.py``."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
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
        op.create_index("ix_notes_owner", "notes", ["owner", "id", "created"])
        op.create_index("ix_notes_owner_created", "notes", ["owner", "created", "id"])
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


def test_migration_rules_judge_each_migration_on_its_own() -> None:
    found = lint.migration_violations(_HISTORY, ["b2_change.py"])
    assert {(item.rule, item.table, item.item) for item in found} == {
        ("db-rename-before-drop", "notes", "title"),
        ("db-rename-before-drop", "drafts", ""),
        # A column swap inside one migration drops the original column.
        ("db-rename-before-drop", "notes", "kind"),
        # Recreated under its own name, even with columns appended; the new name passes.
        ("db-index-changed-in-place", "notes", "ix_notes_owner"),
        ("db-primary-key-change", "notes", ""),
        ("db-no-foreign-keys", "notes", ""),
        ("db-no-stored-procedures", "?", ""),
    }
    assert all(item.path == "b2_change.py" and item.line > 0 for item in found)
    # Only the checked migrations are judged.
    assert lint.migration_violations(_HISTORY, []) == []

    def rules(upgrade: str) -> set[tuple[str, str, str]]:
        return _rules(_single(upgrade), ["b2_change.py"])

    # A new table's key is the migration's own; created only on some engines, it is not.
    assert (
        rules(
            'op.create_table("scratch", sa.Column("id", sa.Integer))\n'
            'op.create_primary_key("pk_scratch", "scratch", ["id"])'
        )
        == set()
    )
    assert rules(
        """
        if op.get_bind().dialect.name == "mysql":
            op.create_table("scratch", sa.Column("id", sa.Integer))
        op.create_primary_key("pk_scratch", "scratch", ["id"])
        """
    ) == {("db-primary-key-change", "scratch", "")}
    # A create that may keep an existing table, or makes a temporary one, is not new.
    assert rules(
        'op.create_table("notes", sa.Column("id", sa.Integer, primary_key=True),'
        " if_not_exists=True)\n"
        'op.drop_constraint("notes_pkey", "notes")'
    ) == {("db-primary-key-change", "notes", "")}
    for create in ("CREATE TABLE IF NOT EXISTS notes", "CREATE TEMPORARY TABLE notes"):
        assert rules(
            f'op.execute("{create} (id INT)")\nop.execute("ALTER TABLE notes DROP PRIMARY KEY")'
        ) == {("db-primary-key-change", "notes", "")}, create
    # Raw SQL changes primary keys and declares foreign keys too.
    assert rules('op.execute("ALTER TABLE notes DROP PRIMARY KEY, ADD PRIMARY KEY (id)")') == {
        ("db-primary-key-change", "notes", "")
    }
    assert rules(
        'op.execute("ALTER TABLE notes ADD CONSTRAINT fk_owner FOREIGN KEY (owner) '
        'REFERENCES users (id)")'
    ) == {("db-no-foreign-keys", "?", "")}
    assert (
        rules(
            'op.execute("CREATE TABLE scratch (id INT PRIMARY KEY)")\n'
            'op.execute("ALTER TABLE scratch ADD PRIMARY KEY (id)")'
        )
        == set()
    )


def test_sql_the_check_cannot_read_is_reported() -> None:
    def rules(upgrade: str) -> set[tuple[str, str, str]]:
        return _rules(_single(upgrade), ["b2_change.py"])

    unchecked = {("db-unchecked-sql", "?", "")}
    # Text the lint can't resolve: a parameter, a computed string, an unresolved text().
    assert rules("op.execute(statement)") == unchecked
    assert rules('op.execute(sa.text(" ".join(parts)))') == unchecked
    assert rules('bind = op.get_bind()\nbind.exec_driver_sql(_SQL.format(table="notes"))') == (
        unchecked
    )
    # A constant, a module constant, and an f-string whose parts all resolve read; so do
    # SQLAlchemy constructs, which drop and rename nothing.
    assert rules('op.execute("UPDATE notes SET body = NULL")') == set()
    assert rules("op.execute(sa.text(_TABLE))") == set()
    assert rules('op.execute(f"UPDATE {_TABLE} SET body = NULL")') == set()
    assert rules('op.execute(sa.update(sa.table("notes")).values(body=None))') == set()
    # An f-string with any part the lint can't resolve is not readable SQL, and may
    # rename, so a deprecated drop next to it is unstaged.
    assert rules('op.execute(f"UPDATE {table} SET body = NULL")') == unchecked
    assert rules('statement = make_sql()\nop.execute(f"{statement}")') == unchecked
    assert rules(
        'clause = make_sql()\nop.execute(f"ALTER TABLE notes {clause}")\n'
        'op.drop_column("notes", "body_deprecated")'
    ) == {*unchecked, ("db-rename-before-drop", "notes", "body_deprecated")}
    # MySQL runs `/*! ... */` comments, so their SQL is judged; an ordinary comment isn't.
    for executable in ("/*!50000 DROP TABLE notes */", "/*! DROP TABLE notes */"):
        assert rules(f'op.execute("{executable}")') == {("db-rename-before-drop", "notes", "")}, (
            executable
        )
    assert rules('op.execute("/* DROP TABLE notes */ SELECT 1")') == set()
    # Where a string ends differs by engine after `\\'`, and a block, prepared
    # statement or procedure call runs SQL the text doesn't show: not readable.
    assert rules("op.execute(\"SELECT 'a\\\\'', 1; DROP TABLE notes\")") == unchecked
    assert (
        rules("op.execute(\"DO $$ BEGIN EXECUTE 'DROP TABLE ' || 'notes'; END $$\")") == unchecked
    )
    assert rules("op.execute(\"PREPARE s FROM 'DROP TABLE notes'; EXECUTE s\")") == unchecked
    assert rules('op.execute("CALL purge_notes()")') == unchecked
    # SQL the lint can't read may rename, so no drop in that migration is staged.
    assert rules('op.execute(statement)\nop.drop_column("notes", "body_deprecated")') == {
        *unchecked,
        ("db-rename-before-drop", "notes", "body_deprecated"),
    }
    # Wrappers and keyword arguments read through to their SQL, so a drop in it is
    # judged; any other wrapper, or SQL behind one that can't be read, is reported.
    drop_sql = '"ALTER TABLE notes DROP COLUMN body"'
    for wrapped in (
        f"op.execute(sa.text({drop_sql}).bindparams())",
        f"op.execute(sa.text({drop_sql}).execution_options(autocommit=True))",
        f"op.execute(sa.DDL({drop_sql}))",
        f"op.execute(sqltext={drop_sql})",
        f"op.get_bind().execute(statement=sa.text({drop_sql}))",
    ):
        assert rules(wrapped) == {("db-rename-before-drop", "notes", "body")}, wrapped
    for unreadable in (
        "op.execute(sa.text(statement).bindparams())",
        "op.execute(sa.DDL(statement))",
        "op.execute(sqltext=statement)",
        f"op.execute(sa.text({drop_sql}).compile())",
        "op.execute(make_sql())",
    ):
        assert rules(unreadable) == unchecked, unreadable
    # Operations the check can't name, and drops it can't classify, are reported.
    assert rules('getattr(op, name)("notes")') == unchecked
    assert rules("helper_from_elsewhere(op)") == unchecked
    assert rules('op.execute("DROP TEMPORARY TABLE notes")') == unchecked
    assert rules('op.execute("ALTER TABLE notes DROP PARTITION p2024")') == unchecked
    # Reviewed and suppressed with a reason, it passes.
    history = _single(
        "op.execute(statement)  # custom-lint: disable=db-unchecked-sql -- reviewed: one UPDATE"
    )
    found = lint.migration_violations(history, ["b2_change.py"])
    assert [item.rule for item in found] == ["db-unchecked-sql"]
    kept, unexplained = lint.apply_suppressions(found, history)
    assert kept == [] and unexplained == []


def test_primary_key_drops_by_constraint_name_are_key_changes() -> None:
    def rules(upgrade: str, names: dict[str, str] | None = None) -> set[tuple[str, str, str]]:
        found = lint.migration_violations(_single(upgrade), ["b2_change.py"], names or {})
        return {(item.rule, item.table, item.item) for item in found}

    change = {("db-primary-key-change", "notes", "")}
    for upgrade in (
        'op.drop_constraint("notes_pkey", "notes")',
        'op.drop_constraint("pk_notes", "notes")',
        'op.execute("ALTER TABLE notes DROP CONSTRAINT IF EXISTS notes_pkey")',
        'op.execute(\'ALTER TABLE "notes" DROP CONSTRAINT "PK_NOTES"\')',
    ):
        assert rules(upgrade) == change, upgrade
    # The name the model declares counts too; another constraint's name does not.
    assert rules('op.drop_constraint("notes_key", "notes")', {"notes": "notes_key"}) == change
    assert rules('op.drop_constraint("uq_notes_owner", "notes")') == set()
    assert rules('op.execute("ALTER TABLE notes DROP CONSTRAINT uq_notes_owner")') == set()
    # A table this migration creates on every path shapes its own key.
    assert (
        rules(
            'op.create_table("notes", sa.Column("id", sa.Integer))\n'
            'op.drop_constraint("notes_pkey", "notes")'
        )
        == set()
    )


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
    """One migration whose ``upgrade()`` runs ``upgrade``, plus module-level ``helpers``."""
    source = _migration("b2", "a1", upgrade) + (
        f"\n\n{textwrap.dedent(helpers)}" if helpers else ""
    )
    return {"b2_change.py": source}


def _rules(history: dict[str, str], checked: list[str]) -> set[tuple[str, str, str]]:
    found = lint.migration_violations(history, checked)
    return {(item.rule, item.table, item.item) for item in found}


def test_drop_needs_a_deprecated_name_from_an_earlier_migration() -> None:
    def rules(upgrade: str, *, helpers: str = "") -> set[tuple[str, str, str]]:
        return _rules(_single(upgrade, helpers=helpers), ["b2_change.py"])

    drop_body = {("db-rename-before-drop", "notes", "body")}
    # Names an earlier migration marked deprecated may be dropped.
    assert rules('op.drop_column("notes", "body_deprecated")') == set()
    assert rules('op.drop_table("notes_deprecated")') == set()
    # A `deprecated` name this migration creates or adds was never deployed: unstaged.
    created = {("db-rename-before-drop", "scratch_deprecated", "")}
    assert (
        rules(
            'op.create_table("scratch_deprecated", sa.Column("id", sa.Integer))\n'
            'op.drop_table("scratch_deprecated")'
        )
        == created
    )
    added = {("db-rename-before-drop", "notes", "scratch_deprecated")}
    assert (
        rules(
            'op.add_column("notes", sa.Column("scratch_deprecated", sa.Integer))\n'
            'op.drop_column("notes", "scratch_deprecated")'
        )
        == added
    )
    batch_added = """
        with op.batch_alter_table("notes") as batch_op:
            batch_op.add_column(sa.Column("scratch_deprecated", sa.Integer))
            batch_op.drop_column("scratch_deprecated")
    """
    assert rules(batch_added) == added
    assert rules(
        'op.create_table("notes2", sa.Column("scratch_deprecated", sa.Integer))\n'
        'op.drop_column("notes2", "scratch_deprecated")'
    ) == {("db-rename-before-drop", "notes2", "scratch_deprecated")}
    assert (
        rules(
            'op.execute("CREATE TABLE scratch_deprecated (id INT)")\n'
            'op.execute("DROP TABLE scratch_deprecated")'
        )
        == created
    )
    assert (
        rules(
            'op.execute("ALTER TABLE notes ADD COLUMN scratch_deprecated INT")\n'
            'op.execute("ALTER TABLE notes DROP COLUMN scratch_deprecated")'
        )
        == added
    )
    # Added in an arm the drop can't follow, or after the drop: the drop is staged.
    other_arm = """
        if op.get_bind().dialect.name == "mysql":
            op.add_column("notes", sa.Column("body_deprecated", sa.Integer))
        else:
            op.drop_column("notes", "body_deprecated")
    """
    assert rules(other_arm) == set()
    assert (
        rules(
            'op.drop_column("notes", "body_deprecated")\n'
            'op.add_column("notes", sa.Column("body_deprecated", sa.Integer))'
        )
        == set()
    )
    # Adding a different column, or one to another table, doesn't affect the drop.
    assert (
        rules(
            'op.add_column("notes", sa.Column("summary", sa.Integer))\n'
            'op.add_column("drafts", sa.Column("body_deprecated", sa.Integer))\n'
            'op.drop_column("notes", "body_deprecated")'
        )
        == set()
    )
    # Dropping a table and creating another under its name loses the old rows.
    assert rules(
        'op.drop_table("notes")\nop.create_table("notes", sa.Column("id", sa.Integer))'
    ) == {("db-rename-before-drop", "notes", "")}
    # A replacement created or renamed into the name, before or after, keeps no data.
    assert (
        rules(
            'op.drop_column("notes", "body")\n'
            'op.alter_column("notes", "title", new_column_name="body")'
        )
        == drop_body
    )
    assert (
        rules(
            'op.drop_column("notes", "body")\n'
            'op.add_column("notes", sa.Column("replacement", sa.Integer))\n'
            'op.alter_column("notes", "replacement", new_column_name="body")'
        )
        == drop_body
    )
    # The rename to a deprecated name has to be in an earlier, deployed migration.
    assert rules(
        'op.alter_column("notes", "body", new_column_name="body_deprecated")\n'
        'op.drop_column("notes", "body_deprecated")\n'
        'op.rename_table("drafts", "drafts_deprecated")\n'
        'op.drop_table("drafts_deprecated")'
    ) == {
        ("db-rename-before-drop", "notes", "body_deprecated"),
        ("db-rename-before-drop", "drafts_deprecated", ""),
    }
    # Each dialect branch drops the deprecated column; only one runs on an engine.
    assert (
        rules(
            """
            if op.get_bind().dialect.name == "mysql":
                op.drop_column("notes", "body_deprecated")
            else:
                with op.batch_alter_table("notes") as batch_op:
                    batch_op.drop_column("body_deprecated")
            """
        )
        == set()
    )
    # Creating and dropping an object in one migration is not staged either; in
    # alternative branches the creation may not even run on the engine that drops.
    assert rules(
        'op.create_table("scratch", sa.Column("id", sa.Integer))\n'
        'op.add_column("notes", sa.Column("tmp", sa.Integer))\n'
        'op.drop_column("notes", "tmp")\n'
        'op.drop_table("scratch")'
    ) == {("db-rename-before-drop", "notes", "tmp"), ("db-rename-before-drop", "scratch", "")}
    assert (
        rules(
            """
            if op.get_bind().dialect.name == "mysql":
                op.add_column("notes", sa.Column("body", sa.Integer))
            else:
                op.drop_column("notes", "body")
            """
        )
        == drop_body
    )
    # Renames written in raw SQL count like Alembic renames, so a raw rename to a
    # deprecated name and its drop in one migration are unstaged.
    for rename, drop, finding in (
        (
            'op.execute("ALTER TABLE notes RENAME COLUMN body TO body_deprecated")',
            'op.execute("ALTER TABLE notes DROP COLUMN body_deprecated")',
            ("db-rename-before-drop", "notes", "body_deprecated"),
        ),
        (
            'op.execute("ALTER TABLE `notes` CHANGE body body_deprecated INT")',
            'op.drop_column("notes", "body_deprecated")',
            ("db-rename-before-drop", "notes", "body_deprecated"),
        ),
        (
            'op.execute("ALTER TABLE IF EXISTS notes RENAME TO notes_deprecated")',
            'op.execute("DROP TABLE notes_deprecated")',
            ("db-rename-before-drop", "notes_deprecated", ""),
        ),
        (
            'op.execute("RENAME TABLE drafts TO drafts_old, notes TO notes_deprecated")',
            'op.drop_table("notes_deprecated")',
            ("db-rename-before-drop", "notes_deprecated", ""),
        ),
    ):
        assert rules(f"{rename}\n{drop}") == {finding}, rename
        assert rules(f"{drop}\n{rename}") == {finding}, rename
    # Renaming into a name in other case is the same name, so the drop is unstaged.
    assert rules(
        'op.execute("ALTER TABLE notes RENAME TO NOTES_DEPRECATED")\n'
        'op.drop_table("notes_deprecated")'
    ) == {("db-rename-before-drop", "notes_deprecated", "")}
    # A rename this migration makes that the lint can't read leaves no drop staged; an
    # index or constraint rename renames no table or column.
    assert rules(
        'op.execute(f"ALTER TABLE notes RENAME COLUMN title TO {_COLUMN}")\n'
        'op.drop_column("notes", "body_deprecated")'
    ) == {("db-rename-before-drop", "notes", "body_deprecated"), ("db-unchecked-sql", "?", "")}
    assert rules(
        'op.alter_column("notes", "body", new_column_name=_COLUMN)\n'
        'op.drop_column("notes", "body_deprecated")'
    ) == {("db-rename-before-drop", "notes", "body_deprecated")}
    assert rules(
        'op.execute("ALTER TABLE notes RENAME")\nop.drop_column("notes", "body_deprecated")'
    ) == {("db-rename-before-drop", "notes", "body_deprecated")}
    assert (
        rules(
            'op.execute("ALTER TABLE notes RENAME INDEX ix_a TO ix_b")\n'
            'op.execute("ALTER INDEX ix_c RENAME TO ix_d")\n'
            'op.drop_column("notes", "body_deprecated")'
        )
        == set()
    )
    # Helper parameters are bound to the call's literals.
    helpers = """
        def _add(table, column):
            op.add_column(table, sa.Column(column, sa.Integer))

        def _drop(table, column):
            op.drop_column(table, column)
        """
    assert (
        rules('_add("notes", "temporary")\n_drop("notes", "body")', helpers=helpers) == drop_body
    )
    assert rules('_add("notes", "temporary")\n_drop("notes", "temporary")', helpers=helpers) == {
        ("db-rename-before-drop", "notes", "temporary")
    }
    # A name the lint can't resolve is reported when it is dropped.
    assert rules(
        'for column in ("body", "title"):\n    _drop("notes", column)', helpers=helpers
    ) == {("db-rename-before-drop", "notes", "?")}
    # A module-level helper sees module constants, never its caller's locals: this
    # drops `notes` (the module's `_TABLE`), not the `scratch` table made here.
    assert rules(
        '_TABLE = "scratch"\nop.create_table(_TABLE, sa.Column("id", sa.Integer))\n_drop_table()',
        helpers="""
        def _drop_table():
            op.drop_table(_TABLE)
        """,
    ) == {("db-rename-before-drop", "notes", "")}
    # A nested helper sees the function that defines it, so this one drops `scratch`
    # (unstaged, though this migration made it); a sibling it calls is followed too.
    assert rules(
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
    ) == drop_body | {("db-rename-before-drop", "scratch", "")}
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
        assert rules(statement) == {("db-rename-before-drop", "notes", item)}, statement
    assert rules('op.execute("ALTER TABLE notes DROP COLUMN body_deprecated")') == set()
    # Dropping a default, a constraint or an index in SQL drops no column, and SQL text
    # inside a string literal runs nothing.
    assert (
        rules(
            'op.execute("ALTER TABLE notes ALTER COLUMN body DROP DEFAULT")\n'
            'op.execute("ALTER TABLE notes ALTER COLUMN body DROP NOT NULL")\n'
            "op.execute(\"SELECT 'DROP TABLE notes'\")"
        )
        == set()
    )

    # Only a name bound once, by a plain top-level assignment, resolves: a branch, a
    # loop or a second binding may leave a different value on some engine.
    unresolved_table = {("db-rename-before-drop", "?", "")}
    on_postgres = 'if op.get_bind().dialect.name == "postgresql":\n'
    assert (
        rules(f'name = "notes"\n{on_postgres}    name = "notes_deprecated"\nop.drop_table(name)')
        == unresolved_table
    )
    assert rules(
        f'column = "body"\n{on_postgres}    column = "body_deprecated"\n'
        'op.drop_column("notes", column)'
    ) == {("db-rename-before-drop", "notes", "?")}
    for binding in (
        'name = "notes_deprecated"\nname += ""',
        'if name := "notes_deprecated":\n    pass',
        'for name in ["notes_deprecated"]:\n    pass',
        'try:\n    name = "notes_deprecated"\nexcept Exception:\n    name = "notes"',
        'with op.get_context().autocommit_block():\n    name = "notes_deprecated"',
    ):
        assert rules(f"{binding}\nop.drop_table(name)") == unresolved_table, binding
    # The same holds for module constants, and for one a function rebinds as `global`.
    module = _single("op.drop_table(_DROP)")
    module["b2_change.py"] = module["b2_change.py"].replace(
        '_TABLE = "notes"',
        f'_TABLE = "notes"\n_DROP = "notes"\n{on_postgres}    _DROP = "notes_deprecated"',
    )
    assert _rules(module, ["b2_change.py"]) == unresolved_table
    rebound = _single(
        "op.drop_table(_DROP)",
        helpers='def _rebind():\n    global _DROP\n    _DROP = "notes_deprecated"\n',
    )
    rebound["b2_change.py"] = rebound["b2_change.py"].replace(
        '_TABLE = "notes"', '_TABLE = "notes"\n_DROP = "notes_deprecated"'
    )
    assert _rules(rebound, ["b2_change.py"]) == unresolved_table
    # Controls: one local assignment, a module constant, and a helper given a literal.
    assert rules('name = "notes_deprecated"\nop.drop_table(name)') == set()
    constant = _single("op.drop_table(_OLD)")
    constant["b2_change.py"] = constant["b2_change.py"].replace(
        '_TABLE = "notes"', '_TABLE = "notes"\n_OLD = "notes_deprecated"'
    )
    assert _rules(constant, ["b2_change.py"]) == set()
    assert (
        rules('_drop("notes_deprecated")', helpers="def _drop(table):\n    op.drop_table(table)\n")
        == set()
    )
    # A drop on a table this migration renames, from or to, can't be tied to an earlier
    # column rename, so it is never staged.
    for upgrade in (
        'op.alter_column("notes", "body", new_column_name="body_deprecated")\n'
        'op.rename_table("notes", "archive")\n'
        'op.drop_column("archive", "body_deprecated")',
        'op.execute("ALTER TABLE notes RENAME COLUMN body TO body_deprecated")\n'
        'op.execute("ALTER TABLE notes RENAME TO archive")\n'
        'op.execute("ALTER TABLE archive DROP COLUMN body_deprecated")',
        'op.execute("RENAME TABLE notes TO archive")\n'
        'op.drop_column("archive", "body_deprecated")',
    ):
        assert rules(upgrade) == {("db-rename-before-drop", "archive", "body_deprecated")}, upgrade
    assert rules(
        'op.rename_table("notes_deprecated", "notes_kept")\nop.drop_table("notes_deprecated")'
    ) == {("db-rename-before-drop", "notes_deprecated", "")}


def test_index_recreated_under_its_name_is_an_in_place_change() -> None:
    def rules(upgrade: str) -> set[tuple[str, str, str]]:
        return _rules(_single(upgrade), ["b2_change.py"])

    in_place = {("db-index-changed-in-place", "notes", "ix_notes_owner")}
    # Whatever the columns, and in either order, recreating under the name is in place.
    assert (
        rules(
            'op.drop_index("ix_notes_owner", table_name="notes")\n'
            'op.create_index("ix_notes_owner", "notes", ["owner", "id"])'
        )
        == in_place
    )
    assert (
        rules(
            """
        with op.batch_alter_table("notes") as batch_op:
            batch_op.drop_index(op.f("ix_notes_owner"))
            batch_op.create_index(op.f("ix_notes_owner"), ["owner", "created", "id"])
        """
        )
        == in_place
    )
    assert (
        rules(
            'op.create_index("ix_notes_owner", "notes", ["owner", "id"])\n'
            'op.drop_index("ix_notes_owner", table_name="notes")'
        )
        == in_place
    )
    assert rules(
        'op.execute("DROP INDEX ix_notes_owner ON notes")\n'
        'op.execute("CREATE INDEX ix_notes_owner ON notes (owner, id, created)")'
    ) == {("db-index-changed-in-place", "?", "ix_notes_owner")}
    # Identifiers match without case, as the engines match unquoted ones.
    assert rules(
        'op.drop_index("IX_NOTES_OWNER", table_name="Notes")\n'
        'op.create_index("ix_notes_owner", "notes", ["owner", "id"])'
    ) == {("db-index-changed-in-place", "notes", "ix_notes_owner")}
    # The same name on another table is a different index; a drop whose table the
    # lint can't read matches the name on any table.
    assert (
        rules(
            'op.drop_index("ix_owner", table_name="notes")\n'
            'op.create_index("ix_owner", "drafts", ["owner", "id"])'
        )
        == set()
    )
    assert rules(
        'op.execute("DROP INDEX ix_owner")\nop.create_index("ix_owner", "drafts", ["owner", "id"])'
    ) == {("db-index-changed-in-place", "drafts", "ix_owner")}
    # The extension under a new name, retiring the old index, passes.
    assert (
        rules(
            'op.create_index("ix_notes_owner_created", "notes", ["owner", "created", "id"])\n'
            'op.drop_index("ix_notes_owner", table_name="notes")'
        )
        == set()
    )
    # A drop and a create in different arms of one branch never run on one engine.
    exclusive = """
        if op.get_bind().dialect.name == "postgresql":
            op.drop_index("ix_notes_owner", table_name="notes")
        else:
            op.create_index("ix_notes_owner", "notes", ["owner", "id"])
    """
    assert rules(exclusive) == set()
    match_arms = """
        match op.get_bind().dialect.name:
            case "postgresql":
                op.drop_index("ix_notes_owner", table_name="notes")
            case _:
                op.create_index("ix_notes_owner", "notes", ["owner", "id"])
    """
    assert rules(match_arms) == set()
    # A drop in both arms, then a create after the branch, does recreate it.
    both_arms = """
        if op.get_bind().dialect.name == "postgresql":
            op.drop_index("ix_notes_owner", table_name="notes")
        else:
            op.execute("DROP INDEX ix_notes_owner ON notes")
        op.create_index("ix_notes_owner", "notes", ["owner", "id"])
    """
    assert rules(both_arms) == {("db-index-changed-in-place", "notes", "ix_notes_owner")}
    # A drop and a create in the same arm do too.
    same_arm = """
        if op.get_bind().dialect.name == "postgresql":
            op.drop_index("ix_notes_owner", table_name="notes")
            op.create_index("ix_notes_owner", "notes", ["owner", "id"])
    """
    assert rules(same_arm) == {("db-index-changed-in-place", "notes", "ix_notes_owner")}
    # A `try` body may run part way before its handler, so the two are not alternatives.
    try_handler = """
        try:
            op.drop_index("ix_notes_owner", table_name="notes")
        except Exception:
            op.create_index("ix_notes_owner", "notes", ["owner", "id"])
    """
    assert rules(try_handler) == {("db-index-changed-in-place", "notes", "ix_notes_owner")}
    # A helper that branches, called twice, gets new branches each time.
    helper_twice = _single(
        "_rebuild(True)\n_rebuild(False)",
        helpers="""
        def _rebuild(drop):
            if drop:
                op.drop_index("ix_notes_owner", table_name="notes")
            else:
                op.create_index("ix_notes_owner", "notes", ["owner", "id"])
        """,
    )
    assert _rules(helper_twice, ["b2_change.py"]) == {
        ("db-index-changed-in-place", "notes", "ix_notes_owner")
    }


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
    # A helper bound once to another name, locally or at module level, runs the same code.
    cleanup = 'def _cleanup():\n    op.drop_table("notes")\n'
    direct = _rules(_single("_cleanup()", helpers=cleanup), ["b2_change.py"])
    assert direct == {("db-rename-before-drop", "notes", "")}
    assert _rules(_single("cleanup = _cleanup\ncleanup()", helpers=cleanup), ["b2_change.py"]) == (
        direct
    )
    assert (
        _rules(_single("cleanup()", helpers=cleanup + "\ncleanup = _cleanup\n"), ["b2_change.py"])
        == direct
    )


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
        "creates a stored event (`e`)",
        "creates a stored procedure (`p`)",
        "creates a stored trigger (`t`)",
    ]
    # One finding per routine, so a statement that declares two reports both.
    two = _single(
        """
        op.execute(
            "CREATE FUNCTION old_value() RETURNS integer LANGUAGE SQL AS 'SELECT 1'; "
            "CREATE FUNCTION new_value() RETURNS integer LANGUAGE SQL AS 'SELECT 2'"
        )
        """
    )
    assert sorted(item.detail for item in lint.migration_violations(two, ["b2_change.py"])) == [
        "function new_value",
        "function old_value",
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


def test_ci_rejects_a_newly_grandfathered_finding_at_the_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    # A repository whose merge base has a baseline and one existing migration.
    base = {
        "existing_tables": ["notes"],
        "existing_migrations": ["a1_old.py"],
        "violations": ["db-no-text notes.body", "db-no-json notes.doc"],
    }
    migration = f"{lint.MIGRATIONS_DIR.as_posix()}/a1_old.py"
    old_source = _migration("a1", None, 'op.create_table("notes", sa.Column("id", sa.Integer))')
    (tmp_path / "dev/lint").mkdir(parents=True)
    (tmp_path / lint.MIGRATIONS_DIR).mkdir(parents=True)
    (tmp_path / "dev/lint" / lint.BASELINE.name).write_text(json.dumps(base), encoding="utf-8")
    (tmp_path / migration).write_text(old_source, encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    git(tmp_path, "branch", "base")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(lint.BASE_REF_ENV, "base")
    monkeypatch.setenv(lint.REQUIRE_BASE_ENV, "1")

    # Shrinking the baseline is fine; grandfathering a new case in any section is not.
    shrunk = {**base, "violations": ["db-no-text notes.body"]}
    assert lint._base_checks(shrunk, {}, set()) == ([], [])
    grown = {
        "existing_tables": ["notes", "drafts"],
        "existing_migrations": ["a1_old.py", "b2_new.py"],
        "violations": [*base["violations"], "db-no-float notes.ratio"],
    }
    edited = old_source.replace(
        'op.create_table("notes", sa.Column("id", sa.Integer))',
        'op.create_table("notes", sa.Column("id", sa.Integer))\n'
        '    op.drop_column("drafts", "body")',
    )
    (tmp_path / migration).write_text(edited, encoding="utf-8")
    messages, found = lint._base_checks(grown, {migration: edited}, {"a1_old.py"})
    assert [message.split("`")[1:4] for message in messages] == [
        ["drafts", " was added to ", "existing_tables"],
        ["b2_new.py", " was added to ", "existing_migrations"],
        ["db-no-float notes.ratio", " was added to ", "violations"],
    ]
    # The edit to the existing migration is checked too, against its merge-base copy.
    assert [(item.rule, item.table, item.item) for item in found] == [
        ("db-rename-before-drop", "drafts", "body")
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
    # A routine added to a statement that already declared one is new.
    one = "op.execute(\"CREATE FUNCTION old_value() RETURNS integer LANGUAGE SQL AS 'SELECT 1'\")"
    two = (
        "op.execute(\"CREATE FUNCTION old_value() RETURNS integer LANGUAGE SQL AS 'SELECT 1'; \"\n"
        "        \"CREATE FUNCTION new_value() RETURNS integer LANGUAGE SQL AS 'SELECT 2'\")"
    )
    before = _single(one)
    after = _single(two)
    found = lint.edited_migration_violations(after, path, before[path])
    assert [(item.rule, item.detail) for item in found] == [
        ("db-no-stored-procedures", "function new_value")
    ]
    # So is replacing one unreadable statement with another.
    found = lint.edited_migration_violations(
        _single("op.execute(make_other_sql())"), path, _single("op.execute(make_sql())")[path]
    )
    assert [(item.rule, item.detail) for item in found] == [
        ("db-unchecked-sql", "make_other_sql()")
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
