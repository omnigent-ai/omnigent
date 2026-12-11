"""Tests for ``dev/lint/lint_db_schema.py``."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

import sqlalchemy as sa
import yaml
from sqlalchemy.dialects.mysql import VARBINARY

import dev.lint.lint_db_schema as lint
from dev.lint._framework import disabled_rules_by_line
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
        sa.Index("ix_clean_trigram", "name", postgresql_using="gin"),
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


def test_migration_rules_skip_unchecked_migrations() -> None:
    assert lint.migration_violations(_HISTORY, []) == []


def test_index_appending_columns_is_not_an_in_place_change() -> None:
    history = dict(_HISTORY)
    history["b2_change.py"] = _migration(
        "b2",
        "a1",
        """
        op.drop_index("ix_notes_owner", table_name="notes")
        op.create_index("ix_notes_owner", "notes", ["owner", "id", "created"])
        """,
    )
    assert lint.migration_violations(history, ["b2_change.py"]) == []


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


def test_suppression_names_the_sub_rule_or_the_whole_rule() -> None:
    source = (
        "a = 1  # custom-lint: disable=db-no-float -- ratio of two floats\n"
        "b = 2  # custom-lint: disable=db-schema -- reviewed\n"
    )
    disabled = {"m.py": disabled_rules_by_line(source)}
    for line, rule, expected in ((1, "db-no-float", True), (1, "db-no-json", False)):
        violation = lint.Violation(rule, "t", "c", "", "m.py", line)
        assert lint._suppressed(violation, disabled) is expected
    assert lint._suppressed(lint.Violation("db-no-json", "t", "c", "", "m.py", 2), disabled)


def test_precommit_hook_runs_when_only_the_baseline_changes() -> None:
    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text())
    hook = next(
        hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "custom-lint"
    )
    assert re.search(hook["files"], lint.BASELINE.relative_to(Path.cwd()).as_posix())
