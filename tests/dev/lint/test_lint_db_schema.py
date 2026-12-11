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
from sqlalchemy.dialects.mysql import LONGTEXT, VARBINARY

import dev.lint.lint_db_schema as lint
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


def test_generated_and_identity_columns_get_only_their_own_finding() -> None:
    table = sa.Table(
        "generated",
        sa.MetaData(),
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("doubled", sa.BigInteger, sa.Computed("id * 2")),
    )
    assert _findings(table, new_table=True) == {
        ("db-no-auto-increment", "id"),
        ("db-no-generated-columns", "doubled"),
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
        op.execute(
            "CREATE TRIGGER t AFTER UPDATE ON links FOR EACH ROW SET @a = 1"
        )
        """
    history = _single(upgrade)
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
    assert [message.split(":")[:2] for message in unexplained] == [["b2_change.py", str(bare)]]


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


def test_precommit_hook_runs_when_only_the_baseline_changes() -> None:
    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text())
    hook = next(
        hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "custom-lint"
    )
    assert re.search(hook["files"], lint.BASELINE.relative_to(Path.cwd()).as_posix())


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
    reworded = {**_HISTORY, path: base_source.replace("pass", "pass  # no-op")}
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


def test_suppression_without_a_reason_is_reported() -> None:
    source = (
        "a = 1  # custom-lint: disable=db-no-float -- ratio of two floats\n"
        "b = 2  # custom-lint: disable=db-no-float\n"
        "# custom-lint: disable-next=db-no-json -- reviewed\n"
        "c = 3\n"
    )
    found = [
        lint.Violation("db-no-float", "t", "a", "", "m.py", 1),
        lint.Violation("db-no-float", "t", "b", "", "m.py", 2),
        lint.Violation("db-no-json", "t", "c", "", "m.py", 4),
    ]
    messages = lint.unexplained_suppressions(found, {"m.py": source})
    assert [message.split(":")[:2] for message in messages] == [["m.py", "2"]]


def test_missing_merge_base_skips_with_a_notice_unless_required(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(lint, "_merge_base", lambda: None)
    monkeypatch.delenv(lint.REQUIRE_BASE_ENV, raising=False)
    assert lint._base_checks({}, {}, set()) == ([], [])
    assert "not checked" in capsys.readouterr().err
    monkeypatch.setenv(lint.REQUIRE_BASE_ENV, "1")
    messages, found = lint._base_checks({}, {}, set())
    assert found == [] and len(messages) == 1 and "no merge base" in messages[0]


def test_column_type_findings_are_keyed_by_mysql_type() -> None:
    """Changing a grandfathered column's type gives it a new key, so it is reported again."""

    def keys(column_type: sa.types.TypeEngine[object]) -> set[str]:
        table = sa.Table(
            "notes",
            sa.MetaData(),
            sa.Column("id", Uuid16(), primary_key=True),
            sa.Column("body", column_type),
        )
        return {found.key for found in lint.table_violations(table, new_table=False)}

    assert keys(sa.Text()) == {"db-no-text notes.body TEXT"}
    assert keys(sa.Text().with_variant(LONGTEXT(), "mysql")) == {"db-no-text notes.body LONGTEXT"}
    assert keys(sa.String(4096)) == {"db-column-size notes.body VARCHAR(4096)"}
    assert keys(sa.String(5000)) == {"db-column-size notes.body VARCHAR(5000)"}
