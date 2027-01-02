"""Check the SQLAlchemy models and new Alembic migrations against the database guide.

``docs/DATABASE_BEST_PRACTICES.md`` is the contract; this rule enforces the parts
of it that can be read from the schema without judging the workload. Each finding
names a sub-rule (``db-*``), the table and column or index, the reason, the fix,
and the guide section.

Model rules run over ``OmnigentBase.metadata`` and ``ConversationBase.metadata``,
with column types compiled for MySQL and PostgreSQL. Migration rules run over the
``upgrade()`` path of every migration not listed in the baseline, and of a listed
migration that the branch edits, reporting only what the edit adds. Each migration
is judged on its own: a drop is staged only when the dropped name contains
``deprecated`` (renamed in an earlier migration, such as ``body_deprecated``) and the
migration renames nothing into it, in Alembic operations or raw SQL; and recreating
an index under a name the migration drops is an in-place change. The lint resolves
only what it can be certain of and reports everything else: a name resolves when it is
a literal, a parameter bound to one, or bound exactly once by a plain top-level
assignment; a drop of any other name, a drop on a table the migration renames, and a
drop next to a rename it can't read are unstaged. SQL it can't read (anything but a
string, ``text()`` or ``DDL()`` of one, through ``.bindparams()``-style wrappers), a
``DROP`` it can't classify, and an operation it can't name are ``db-unchecked-sql``. Whether the
observation period has passed and no code still uses the object is left to review.

The migration check reads direct ``op`` and ``batch_op`` calls, the helpers and aliases
of helpers it can resolve, and raw SQL given as a literal, an f-string whose parts all
resolve, or ``text()``/``DDL()`` of one (MySQL ``/*! ... */`` comments included, since
MySQL runs them). It reports SQL and names it cannot read rather than assuming them
safe. A migration written to evade it is out of scope: the required code-owner review of
``omnigent/db/migrations/`` covers that.

Existing cases are grandfathered in ``db_schema_baseline.json``:

* ``existing_tables``: tables that predate this check. Rules that the guide limits
  to new tables (database defaults) skip them.
* ``existing_migrations``: migration files that predate this check. They are not
  scanned unless edited.
* ``violations``: grandfathered ``<sub-rule> <table>.<column or index>`` model
  findings; column-type findings end with the column's MySQL and PostgreSQL types,
  so changing either reports the column again. A fixed one must be removed.

The baseline may only shrink: an entry that the merge base's copy of the baseline
lacks is reported. The merge base is with ``$DB_SCHEMA_BASE_REF`` (default
``origin/main``). Without one, as in a shallow clone, the growth and edited-migration
checks are skipped with a notice, unless ``DB_SCHEMA_REQUIRE_BASE=1`` (set in CI's
pre-commit job) makes that a failure.

An intentional case carries ``# custom-lint: disable=<sub-rule> -- <reason>`` on
the first line of the column or index definition, or of the migration statement
the finding names (``db-schema`` disables every sub-rule there). A suppression
whose comment gives no ``-- <reason>`` is reported; text outside that comment, such
as a string literal on the same line, does not count.
"""

from __future__ import annotations

import ast
import functools
import inspect
import itertools
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

RULE_NAME = "db-schema"
HINT = (
    "Fix the schema or migration as each message says; the guide is\n"
    "docs/DATABASE_BEST_PRACTICES.md. If a case is intentional, add\n"
    "`# custom-lint: disable=<sub-rule> -- <reason>` on the line the finding names (the\n"
    "first line of the definition or statement), and explain it in the PR. After fixing\n"
    "a grandfathered case, remove it from dev/lint/db_schema_baseline.json. Never add\n"
    "entries to it. The migration rules resolve only names and SQL they are sure of\n"
    "(literals, single plain assignments, text()/DDL() of a string); write the name or\n"
    "SQL that way. For db-unchecked-sql, do that, or suppress it with a reason after\n"
    "confirming it drops, renames and creates nothing the rules cover."
)
BASELINE = Path(__file__).with_name("db_schema_baseline.json")
MIGRATIONS_DIR = Path("omnigent/db/migrations/versions")
GUIDE = "docs/DATABASE_BEST_PRACTICES.md"
BASE_REF_ENV = "DB_SCHEMA_BASE_REF"
REQUIRE_BASE_ENV = "DB_SCHEMA_REQUIRE_BASE"
DEFAULT_BASE_REF = "origin/main"
_BASELINE_SECTIONS = ("existing_tables", "existing_migrations", "violations")

# Most bytes a new column value may take (guide: "Size and layout").
MAX_VALUE_BYTES = 16_383
# InnoDB limits with 16 KiB pages.
MYSQL_MAX_INDEX_KEY_BYTES = 3_072
MYSQL_MAX_ROW_BYTES = 65_535
MYSQL_MAX_SECONDARY_INDEXES = 64
MYSQL_MAX_COLUMNS = 1_017
# Bytes per character of the character sets a model may declare; utf8mb4 is the default.
BYTES_PER_CHAR = {"utf8mb4": 4, "utf32": 4, "utf16": 4, "utf8": 3, "utf8mb3": 3, "ucs2": 2}

_TYPE = re.compile(
    r"((?:NATIONAL\s+)?[A-Z]+(?:\s+(?:PRECISION|VARYING))?)\s*"
    r"(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?"
)
# Multiword and national string types, as their base type and, for MySQL's
# NATIONAL types, the utf8mb3 character set they use.
_TYPE_ALIASES = {
    "NATIONAL VARCHAR": ("VARCHAR", "utf8mb3"),
    "NATIONAL CHAR": ("CHAR", "utf8mb3"),
    "NVARCHAR": ("VARCHAR", ""),
    "NCHAR": ("CHAR", ""),
    "CHARACTER VARYING": ("VARCHAR", ""),
}
_CHARSET = re.compile(r"CHARACTER SET (\w+)", re.IGNORECASE)
_TEXT_TYPES = frozenset({"TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT"})
_BLOB_TYPES = frozenset({"TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB"})
_FLOAT_TYPES = frozenset({"FLOAT", "DOUBLE", "DOUBLE PRECISION", "REAL"})
_JSON_TYPES = frozenset({"JSON", "JSONB"})
_TIMESTAMP_TYPES = frozenset({"TIMESTAMP", "DATETIME"})
_CURRENT_TIMESTAMP = re.compile(r"^\s*(CURRENT_TIMESTAMP|now)\s*(\(\s*\d*\s*\))?\s*$", re.I)
_ZERO_DATE = re.compile(r"0000-00-00")
_TEXT_KEY_PART = re.compile(
    r'^\s*[`"]?(\w+)[`"]?(?:\s+(ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?\s*$', re.IGNORECASE
)
_TEXT_DESC = re.compile(r"\bDESC\b", re.IGNORECASE)
_STORED_ROUTINE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:DEFINER\s*=\s*\S+\s+)?"
    r"(PROCEDURE|FUNCTION|TRIGGER|EVENT)\b(?:\s+IF\s+NOT\s+EXISTS)?(?:\s+([`\"]?[\w.]+[`\"]?))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Violation:
    """One finding: a sub-rule, where it is, and what to do about it.

    :param rule: The ``db-*`` sub-rule id, also the suppression id.
    :param table: The table the finding is on.
    :param item: The column, index or constraint name, or ``""`` for the table.
    :param message: Why it violates the guide and how to fix it.
    :param path: Source file, when known.
    :param line: 1-indexed line of the definition or call, when known.
    :param detail: For a column-type finding, the column's MySQL and PostgreSQL
        types, so that a grandfathered column whose type changes on either engine is
        reported again. For a migration finding, what it is about where table and item
        can't say (a routine's kind and name, an unreadable expression), so an edit
        that replaces one with another is reported.
    """

    rule: str
    table: str
    item: str
    message: str
    path: str = ""
    line: int = 0
    detail: str = ""

    @property
    def key(self) -> str:
        """The baseline key: ``<rule> <table>.<item>``, then `` <detail>`` if any."""
        key = f"{self.rule} {self.table}.{self.item}"
        return f"{key} {self.detail}" if self.detail else key

    def render(self) -> str:
        where = f"{self.path}:{self.line}" if self.path else self.table
        subject = f"{self.table}.{self.item}" if self.item else self.table
        return f"{where}: [{self.rule}] {subject}: {self.message}"


# ---------------------------------------------------------------------------
# Model rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SqlType:
    """A compiled column type: its base name, length or precision, scale, charset."""

    name: str
    length: int | None
    scale: int | None
    charset: str

    @property
    def bytes_per_char(self) -> int:
        return BYTES_PER_CHAR.get(self.charset.lower(), 1)


def _compile_type(column: Any, dialect: Any) -> _SqlType | None:
    """The column's type as ``dialect`` renders it, or None if it can't render one."""
    from sqlalchemy.exc import CompileError

    try:
        rendered = dialect.type_compiler_instance.process(column.type, type_expression=column)
    except CompileError:
        return None
    match = _TYPE.match(rendered.strip().upper())
    if match is None:
        return _SqlType(rendered.strip().upper(), None, None, "utf8mb4")
    name = " ".join(match.group(1).split())
    name, implied_charset = _TYPE_ALIASES.get(name, (name, ""))
    length = int(match.group(2)) if match.group(2) else None
    scale = int(match.group(3)) if match.group(3) else None
    charset = _CHARSET.search(rendered)
    if charset:
        return _SqlType(name, length, scale, charset.group(1))
    return _SqlType(name, length, scale, implied_charset or "utf8mb4")


def _effective_type(column: Any, dialect: Any) -> Any:
    """The SQLAlchemy type ``dialect`` uses for the column, after variants and decorators."""
    try:
        return column.type._unwrapped_dialect_impl(dialect)
    except (AttributeError, TypeError, NotImplementedError):
        return column.type


def _dialects() -> tuple[Any, Any]:
    from sqlalchemy.dialects import mysql, postgresql

    return mysql.dialect(), postgresql.dialect()


def _applies_on(item: Any, dialect: Any) -> bool:
    """Whether ``item``'s DDL runs on ``dialect`` (``.ddl_if()`` limits some to SQLite)."""
    condition = getattr(item, "_ddl_if", None)
    if condition is None:
        return True
    if condition.dialect is not None:
        names = (condition.dialect,) if isinstance(condition.dialect, str) else condition.dialect
        if dialect.name not in names:
            return False
    if condition.callable_ is not None:
        try:
            return bool(
                condition.callable_(
                    None, item, None, tables=None, state=condition.state, dialect=dialect
                )
            )
        except (AttributeError, TypeError):  # A predicate that needs a live bind: assume it runs.
            return True
    return True


def _key_part_bytes(sql_type: _SqlType | None, prefix: int | None) -> int | None:
    """Bytes a key part takes toward InnoDB's index key limit, or None if unmeasurable."""
    if sql_type is None:
        return None
    name, length = sql_type.name, sql_type.length
    fixed = {
        "BOOL": 1,
        "BOOLEAN": 1,
        "TINYINT": 1,
        "SMALLINT": 2,
        "MEDIUMINT": 3,
        "DATE": 3,
        "INT": 4,
        "INTEGER": 4,
        "FLOAT": 4,
        "BIGINT": 8,
        "DOUBLE": 8,
        "REAL": 8,
    }
    if name in fixed:
        return fixed[name]
    if name in ("TIMESTAMP", "DATETIME", "TIME"):
        base = {"TIMESTAMP": 4, "DATETIME": 5, "TIME": 3}[name]
        return base + ((length or 0) + 1) // 2
    if name in ("CHAR", "VARCHAR"):
        chars = prefix or length
        return None if chars is None else chars * sql_type.bytes_per_char
    if name in ("BINARY", "VARBINARY"):
        return prefix or length
    if name in _TEXT_TYPES:
        return None if prefix is None else prefix * sql_type.bytes_per_char
    if name in _BLOB_TYPES:
        return prefix
    if name in ("DECIMAL", "NUMERIC"):
        precision, scale = length or 10, sql_type.scale or 0
        return _decimal_bytes(precision - scale) + _decimal_bytes(scale)
    return None


def _decimal_bytes(digits: int) -> int:
    leftover = (0, 1, 1, 2, 2, 3, 3, 4, 4, 4)
    return digits // 9 * 4 + leftover[digits % 9]


def _row_bytes(sql_type: _SqlType | None) -> int | None:
    """Bytes a column counts toward MySQL's row size limit, or None if unmeasurable."""
    if sql_type is None:
        return None
    pointers = {"TINYTEXT": 9, "TINYBLOB": 9, "TEXT": 10, "BLOB": 10, "MEDIUMTEXT": 11}
    pointers |= {"MEDIUMBLOB": 11, "LONGTEXT": 12, "LONGBLOB": 12, "JSON": 12}
    if sql_type.name in pointers:
        return pointers[sql_type.name]
    if sql_type.name in ("VARCHAR", "VARBINARY") and sql_type.length is not None:
        width = sql_type.length * (sql_type.bytes_per_char if sql_type.name == "VARCHAR" else 1)
        return width + (1 if width <= 255 else 2)
    return _key_part_bytes(sql_type, None)


@dataclass(frozen=True)
class _Index:
    """An index, unique constraint or primary key, reduced to what the rules compare."""

    name: str
    columns: tuple[str, ...]
    prefixes: tuple[int | None, ...]
    unique: bool
    primary: bool
    descending: bool
    expression: bool
    ordered: bool
    where: str
    source: Any


def _index_entries(table: Any, dialect: Any) -> list[_Index]:
    """The table's keys that ``dialect`` creates: primary key, unique constraints, indexes."""
    from sqlalchemy import Column, UniqueConstraint
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import TextClause, UnaryExpression

    entries: list[_Index] = []
    if table.primary_key.columns:
        names = tuple(column.name for column in table.primary_key.columns)
        entries.append(
            _Index(
                "PRIMARY", names, (None,) * len(names), True, True, False, False, True, "", None
            )
        )
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint) and _applies_on(constraint, dialect):
            names = tuple(column.name for column in constraint.columns)
            entries.append(
                _Index(
                    _name(constraint),
                    names,
                    (None,) * len(names),
                    True,
                    False,
                    False,
                    False,
                    True,
                    "",
                    constraint,
                )
            )
    for index in table.indexes:
        if not _applies_on(index, dialect):
            continue
        kwargs = index.dialect_kwargs
        # Only MySQL reads `mysql_length`; PostgreSQL indexes the whole column.
        lengths = kwargs.get("mysql_length") if dialect.name == "mysql" else None
        columns: list[str] = []
        prefixes: list[int | None] = []
        descending = expression = False
        ordering = (
            operators.desc_op,
            operators.asc_op,
            operators.nulls_first_op,
            operators.nulls_last_op,
        )
        for part in index.expressions:
            # `desc(col).nulls_last()` nests one ordering modifier inside another.
            while isinstance(part, UnaryExpression) and part.modifier in ordering:
                descending = descending or part.modifier is operators.desc_op
                part = part.element
            if isinstance(part, TextClause):
                # ``text("created_at DESC")``: a column with a direction, as the models
                # write. Any other text naming DESC counts as descending too.
                descending = descending or bool(_TEXT_DESC.search(part.text))
                match = _TEXT_KEY_PART.match(part.text)
                if match and match.group(1) in table.c:
                    part = table.c[match.group(1)]
            if isinstance(part, Column):
                columns.append(part.name)
                if isinstance(lengths, dict):
                    prefixes.append(lengths.get(part.name))
                else:
                    prefixes.append(lengths if isinstance(lengths, int) else None)
            else:
                expression = True
        # Each dialect reads only its own options: `postgresql_using="gin"` still
        # creates an ordinary B-tree on MySQL, and MySQL has no partial indexes.
        if dialect.name == "postgresql":
            ordered = str(kwargs.get("postgresql_using") or "btree").lower() == "btree"
            where = kwargs.get("postgresql_where")
            # `postgresql_ops` text follows each column in the DDL, so it can carry DESC.
            ops = kwargs.get("postgresql_ops") or {}
            if isinstance(ops, dict):
                descending = descending or any(_TEXT_DESC.search(str(op)) for op in ops.values())
        else:
            prefix_kind = str(kwargs.get("mysql_prefix") or "").upper()
            ordered = prefix_kind not in ("FULLTEXT", "SPATIAL")
            where = None
        entries.append(
            _Index(
                _name(index),
                tuple(columns),
                tuple(prefixes),
                bool(index.unique),
                False,
                descending,
                expression,
                ordered,
                "" if where is None else str(where),
                index,
            )
        )
    return entries


def _name(item: Any) -> str:
    """An index or constraint's declared name, or ``""`` when it has none."""
    return item.name if isinstance(item.name, str) else ""


def table_violations(table: Any, *, new_table: bool) -> list[Violation]:
    """Every model-rule finding on one ``sqlalchemy.Table``.

    :param table: The table to check.
    :param new_table: Whether the table postdates the baseline, so rules the guide
        limits to new tables apply.
    """
    from sqlalchemy import Computed, Identity

    mysql_dialect, postgresql_dialect = _dialects()
    found: list[Violation] = []

    def add(rule: str, item: str, message: str) -> None:
        found.append(Violation(rule, table.name, item, message))

    if not table.primary_key.columns:
        add(
            "db-explicit-primary-key",
            "",
            "has no primary key. Declare an explicit, stable primary key, owner first "
            f"({GUIDE} > Primary keys).",
        )
    autoincrement = table.autoincrement_column
    for column in table.columns:
        if column.identity is not None or (column is autoincrement and column.primary_key):
            add(
                "db-no-auto-increment",
                column.name,
                "is an auto-incrementing key. Use an application-assigned id, such as a "
                "16-byte binary UUID in `Uuid16`, and set `autoincrement=False` on integer "
                f"keys ({GUIDE} > Primary keys).",
            )
        found.extend(_column_violations(table, column, mysql_dialect, postgresql_dialect))
        # `Computed` and `Identity` set server_default to themselves; the generated-column
        # and auto-increment rules already report them.
        default = column.server_default
        if isinstance(default, Computed | Identity):
            default = None
        if new_table and default is not None:
            found.extend(_default_violations(table, column, mysql_dialect))
        elif default is not None and _ZERO_DATE.search(_default_text(default)):
            add(
                "db-no-zero-timestamp",
                column.name,
                "defaults to a zero date. Use NULL for an absent time "
                f"({GUIDE} > Nullability, defaults, and timestamps).",
            )
    for foreign_key in sorted(table.foreign_keys, key=lambda key: key.parent.name):
        add(
            "db-no-foreign-keys",
            foreign_key.parent.name,
            f"references `{foreign_key.target_fullname}` with a foreign key. Drop the "
            "constraint and keep the relationship in bounded application operations "
            f"({GUIDE} > Types and constraints).",
        )
    found.extend(_index_violations(table, (mysql_dialect, postgresql_dialect)))
    found.extend(_mysql_limit_violations(table, mysql_dialect))
    return found


def _type_label(sql_type: _SqlType | None) -> str:
    if sql_type is None:
        return "?"
    return sql_type.name if sql_type.length is None else f"{sql_type.name}({sql_type.length})"


def _column_violations(
    table: Any, column: Any, mysql_dialect: Any, postgresql_dialect: Any
) -> Iterator[Violation]:
    from sqlalchemy import Enum

    on_mysql = _compile_type(column, mysql_dialect)
    on_postgresql = _compile_type(column, postgresql_dialect)
    # Both renderings, so widening a grandfathered column on either engine reports it.
    detail = f"mysql={_type_label(on_mysql)} postgresql={_type_label(on_postgresql)}"

    def violation(rule: str, message: str) -> Violation:
        return Violation(rule, table.name, column.name, message, detail=detail)

    if column.computed is not None:
        yield violation(
            "db-no-generated-columns",
            "is a generated column. Maintain an ordinary column in application code "
            f"({GUIDE} > Types and constraints).",
        )
    rendered = [sql_type for sql_type in (on_mysql, on_postgresql) if sql_type is not None]
    names = {sql_type.name for sql_type in rendered}
    if names & _FLOAT_TYPES:
        yield violation(
            "db-no-float",
            "is a binary floating-point type. Use a scaled integer or a DECIMAL with "
            f"deliberate precision and scale ({GUIDE} > Types and constraints).",
        )
    # The type each engine creates: `with_variant` and type decorators resolve per
    # dialect, and a named PostgreSQL ENUM renders as its own name, not "ENUM".
    effective = [
        _effective_type(column, dialect) for dialect in (mysql_dialect, postgresql_dialect)
    ]
    native_enum = any(isinstance(item, Enum) and item.native_enum for item in effective)
    if native_enum or (on_mysql is not None and on_mysql.name in ("ENUM", "SET")):
        yield violation(
            "db-no-native-enum",
            "is a native ENUM. Store a compact integer code with one application "
            f"definition ({GUIDE} > Types and constraints).",
        )
    if names & _JSON_TYPES:
        yield violation(
            "db-no-json",
            "is a native JSON column. Normalize it into a child table, or store a bounded "
            f"opaque binary payload ({GUIDE} > Types and constraints).",
        )
    if names & _TEXT_TYPES:
        yield violation(
            "db-no-text",
            "is a TEXT-family column. Use a bounded VARCHAR for text, or a bounded binary "
            f"payload for serialized data ({GUIDE} > Types and constraints).",
        )
    if on_mysql is not None and on_mysql.name in _BLOB_TYPES:
        yield violation(
            "db-bounded-binary",
            f"is {on_mysql.name} on MySQL. Declare the bound in the type, for example "
            "`BoundedBinary(n)` or `.with_variant(VARBINARY(n), 'mysql')` with n at most "
            f"{MAX_VALUE_BYTES} ({GUIDE} > Opaque binary payloads).",
        )
    unbounded = [
        dialect.name
        for dialect, sql_type in ((mysql_dialect, on_mysql), (postgresql_dialect, on_postgresql))
        if sql_type is None or (sql_type.name in ("VARCHAR", "CHAR") and sql_type.length is None)
    ]
    if unbounded:
        yield violation(
            "db-column-size",
            f"renders no bounded type on {', '.join(unbounded)}. Give the string a length "
            f"of at most {MAX_VALUE_BYTES // 4} characters ({GUIDE} > Size and layout).",
        )
    for sql_type in rendered:
        if sql_type.length is None:
            continue
        if sql_type.name in ("VARCHAR", "CHAR"):
            width = sql_type.length * sql_type.bytes_per_char
        elif sql_type.name in ("VARBINARY", "BINARY"):
            width = sql_type.length
        else:
            continue
        if width > MAX_VALUE_BYTES:
            yield violation(
                "db-column-size",
                f"can hold {width} bytes ({sql_type.name}({sql_type.length})). Keep every "
                f"value at most {MAX_VALUE_BYTES} bytes, or move it to the artifact store "
                f"({GUIDE} > Size and layout).",
            )
            break


def _default_text(server_default: Any) -> str:
    argument = getattr(server_default, "arg", server_default)
    text = getattr(argument, "text", None)
    if text is not None:
        return str(text)
    name = getattr(argument, "name", None)
    if name is not None and hasattr(argument, "clauses"):
        return f"{name}()"
    return str(argument)


def _default_violations(table: Any, column: Any, mysql_dialect: Any) -> Iterator[Violation]:
    text = _default_text(column.server_default)
    if _ZERO_DATE.search(text):
        yield Violation(
            "db-no-zero-timestamp",
            table.name,
            column.name,
            "defaults to a zero date. Use NULL for an absent time "
            f"({GUIDE} > Nullability, defaults, and timestamps).",
        )
        return
    sql_type = _compile_type(column, mysql_dialect)
    is_timestamp = sql_type is not None and sql_type.name in _TIMESTAMP_TYPES
    if is_timestamp and _CURRENT_TIMESTAMP.match(text):
        return
    yield Violation(
        "db-no-default-on-new-table",
        table.name,
        column.name,
        f"declares a database DEFAULT ({text}) on a new table. Have the application "
        "supply the value; only CURRENT_TIMESTAMP on a timestamp column is allowed "
        f"({GUIDE} > Nullability, defaults, and timestamps).",
    )


def _index_violations(table: Any, dialects: Sequence[Any]) -> list[Violation]:
    """Index findings on every dialect that creates the index, each reported once."""
    found: dict[tuple[str, str], Violation] = {}
    for dialect in dialects:
        for violation in _dialect_index_violations(table, dialect):
            found.setdefault((violation.rule, violation.item), violation)
    return list(found.values())


def _dialect_index_violations(table: Any, dialect: Any) -> Iterator[Violation]:
    entries = _index_entries(table, dialect)
    primary = next((entry for entry in entries if entry.primary), None)
    primary_columns = primary.columns if primary else ()
    for entry in entries:
        item = entry.name or ",".join(entry.columns)
        if not entry.primary and not entry.name:
            yield Violation(
                "db-named-index",
                table.name,
                item,
                "is an unnamed unique key or index. Give it an explicit name, since "
                f"engines generate different ones ({GUIDE} > Secondary indexes).",
            )
        if entry.descending:
            yield Violation(
                "db-no-descending-index",
                table.name,
                item,
                "has a descending key part. Use ascending order and a backward scan "
                f"({GUIDE} > Secondary indexes).",
            )
        if entry.primary or entry.unique or not entry.ordered:
            continue
        # A prefix length (`mysql_length`) indexes only the start of a column, which
        # is not the full primary key the tie-breaker needs.
        whole = {
            column
            for column, prefix in zip(entry.columns, entry.prefixes, strict=True)
            if prefix is None
        }
        missing = [column for column in primary_columns if column not in whole]
        if missing:
            yield Violation(
                "db-index-ends-with-primary-key",
                table.name,
                item,
                f"does not contain primary-key column(s) {', '.join(missing)} in full. "
                "Append them so the index gives pagination a unique tie-breaker on every engine "
                f"({GUIDE} > Secondary indexes).",
            )
        covering = _covering_index(entry, entries)
        if covering is not None:
            yield Violation(
                "db-redundant-index",
                table.name,
                item,
                f"is redundant with `{covering.name}`, which starts with the same columns. "
                "Drop it through the staged process once no query relies on it "
                f"({GUIDE} > Secondary indexes).",
            )


def _covering_index(entry: _Index, entries: list[_Index]) -> _Index | None:
    """Another key that serves every seek ``entry`` serves, if any."""
    if entry.expression or not entry.columns:
        return None
    for other in entries:
        if other is entry or other.expression or not other.ordered or other.where != entry.where:
            continue
        if other.columns[: len(entry.columns)] != entry.columns:
            continue
        if other.prefixes[: len(entry.prefixes)] != entry.prefixes:
            continue
        duplicate = other.columns == entry.columns and not other.unique
        # Of two identical non-unique indexes, report the one whose name sorts later.
        if duplicate and other.name > entry.name:
            continue
        return other
    return None


def _mysql_limit_violations(table: Any, mysql_dialect: Any) -> Iterator[Violation]:
    types = {column.name: _compile_type(column, mysql_dialect) for column in table.columns}
    for entry in _index_entries(table, mysql_dialect):
        if entry.expression or not entry.ordered:
            continue
        widths = [
            _key_part_bytes(types.get(column), prefix)
            for column, prefix in zip(entry.columns, entry.prefixes, strict=True)
        ]
        total = sum(width for width in widths if width is not None)
        if total > MYSQL_MAX_INDEX_KEY_BYTES:
            yield Violation(
                "db-mysql-key-length",
                table.name,
                entry.name or ",".join(entry.columns),
                f"has a {total}-byte key on MySQL, over InnoDB's {MYSQL_MAX_INDEX_KEY_BYTES}-"
                "byte limit (utf8mb4 counts 4 bytes per character). Use shorter key types, "
                f"such as 16-byte binary ids ({GUIDE} > Primary keys).",
            )
    row = [_row_bytes(sql_type) for sql_type in types.values()]
    nullable = sum(1 for column in table.columns if column.nullable)
    row_bytes = sum(width for width in row if width is not None) + (nullable + 7) // 8
    if row_bytes > MYSQL_MAX_ROW_BYTES:
        yield Violation(
            "db-mysql-row-size",
            table.name,
            "",
            f"declares {row_bytes} bytes per row on MySQL, over its {MYSQL_MAX_ROW_BYTES}-"
            "byte row limit. Reduce the declared bounds, split the row, or use the artifact "
            f"store ({GUIDE} > Opaque binary payloads).",
        )
    secondary = sum(1 for entry in _index_entries(table, mysql_dialect) if not entry.primary)
    if secondary > MYSQL_MAX_SECONDARY_INDEXES or len(table.columns) > MYSQL_MAX_COLUMNS:
        yield Violation(
            "db-mysql-table-limits",
            table.name,
            "",
            f"has {secondary} indexes and {len(table.columns)} columns; MySQL allows "
            f"{MYSQL_MAX_SECONDARY_INDEXES} and {MYSQL_MAX_COLUMNS}. Split the table "
            f"({GUIDE} > Secondary indexes).",
        )


# ---------------------------------------------------------------------------
# Migration rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Migration:
    name: str
    tree: ast.Module


def _parse_migration(name: str, source: str) -> _Migration:
    return _Migration(name, ast.parse(source))


def _bindings(nodes: Iterable[ast.AST]) -> tuple[Counter[str], set[str]]:
    """How many times each name is bound in the scope ``nodes`` belong to, and the
    names that scope declares ``global`` or ``nonlocal``.

    Bodies of nested functions, classes and lambdas are a different scope and are
    skipped (their name, decorators and defaults bind here). Comprehension targets
    are counted too, which can only make a name less resolvable.
    """
    counts: Counter[str] = Counter()
    declared: set[str] = set()
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            counts[node.name] += 1
            stack.extend(node.decorator_list)
            if not isinstance(node, ast.ClassDef):
                stack.extend(d for d in (*node.args.defaults, *node.args.kw_defaults) if d)
            continue
        if isinstance(node, ast.Lambda):
            stack.extend(d for d in (*node.args.defaults, *node.args.kw_defaults) if d)
            continue
        if isinstance(node, ast.Global | ast.Nonlocal):
            declared.update(node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            counts[node.id] += 1
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            counts[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            counts[node.rest] += 1
        elif isinstance(node, ast.alias):
            counts[(node.asname or node.name).split(".")[0]] += 1
        stack.extend(ast.iter_child_nodes(node))
    return counts, declared


def _single_assignments(
    statements: Sequence[ast.stmt], counts: Counter[str]
) -> dict[str, ast.expr]:
    """Names bound exactly once in their scope, by a plain ``name = value`` (or
    ``name: T = value``) that is itself one of ``statements``, mapped to the value.

    Only such a name can hold one known value wherever it is read; a name bound in a
    branch, loop, ``try`` or ``with``, bound twice, or bound by anything else does not.
    """
    single: dict[str, ast.expr] = {}
    for statement in statements:
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        if isinstance(target, ast.Name) and value is not None and counts[target.id] == 1:
            single[target.id] = value
    return single


def _module_strings(tree: ast.Module) -> dict[str, str | None]:
    """Module constants that resolve to one string, for table names and SQL.

    A name resolves only when the module binds it exactly once, by a plain top-level
    assignment of a string (a literal, a ``+`` of constants, an f-string of them), and
    no function declares it ``global``. Every other module-level name maps to None.
    """
    counts, declared = _bindings(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            declared.update(node.names)
    single = _single_assignments(tree.body, counts)
    strings: dict[str, str | None] = dict.fromkeys(counts)
    for node in tree.body:  # In order, so a constant may build on an earlier one.
        if isinstance(node, ast.Assign | ast.AnnAssign):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name) and target.id in single and target.id not in declared:
                strings[target.id] = _string(single[target.id], strings)
    return strings


def _string(node: ast.AST | None, strings: Mapping[str, str | None]) -> str | None:
    """A string literal, a module constant, ``op.f("...")``, or a ``+`` of those.

    ``strings`` maps names to their values; a name mapped to None (a helper parameter
    the call site doesn't bind to a literal) resolves to nothing.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return strings.get(node.id)
    if isinstance(node, ast.Call) and _call_name(node) == "f" and node.args:
        return _string(node.args[0], strings)  # op.f("ix_name")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string(node.left, strings), _string(node.right, strings)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):  # f"{column}_int"
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                continue
            if not isinstance(value, ast.FormattedValue) or value.format_spec is not None:
                return None
            part = _string(value.value, strings) if value.conversion == -1 else None
            if part is None:
                return None
            parts.append(part)
        return "".join(parts)
    return None


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    func = node.func
    if (  # getattr(op, "drop_table")(...)
        isinstance(func, ast.Call)
        and isinstance(func.func, ast.Name)
        and func.func.id == "getattr"
        and len(func.args) >= 2
        and isinstance(func.args[1], ast.Constant)
        and isinstance(func.args[1].value, str)
    ):
        return func.args[1].value
    return None


def _argument(call: ast.Call, position: int, keyword: str) -> ast.AST | None:
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    return call.args[position] if len(call.args) > position else None


# Where each table-level Alembic operation takes its table: (position, keyword).
_TABLE_ARGUMENT = {
    "create_index": (1, "table_name"),
    "drop_index": (1, "table_name"),
    "create_primary_key": (1, "table_name"),
    "drop_constraint": (1, "table_name"),
    "create_foreign_key": (1, "source_table"),
}
# Calls whose first argument is SQL that runs.
_SQL_CALLS = frozenset({"execute", "exec_driver_sql"})
_SQL_NOISE = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|/\*.*?\*/", re.DOTALL)
# String literals and comments only: identifiers may be quoted in DROP statements.
_SQL_LITERALS = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.DOTALL)
_SQL_IDENTIFIER = r'[`"]?[\w?]+[`"]?(?:\.[`"]?[\w?]+[`"]?)?'
# MySQL (and MariaDB `/*M!`) run the text of `/*! ... */` and `/*!50000 ... */`.
_SQL_EXECUTABLE_COMMENT = re.compile(r"/\*M?!(?:\d{5,6})?(.*?)\*/", re.DOTALL)
# MySQL reads `\'` inside a string as an escaped quote and PostgreSQL does not, so the
# check can't tell where such a string ends, or what runs after it.
_SQL_AMBIGUOUS_ESCAPE = re.compile(r"\\'")
# Statements that run SQL the text doesn't show: an anonymous block, a prepared or
# dynamic statement, a procedure call.
_SQL_HIDDEN_STATEMENT = re.compile(r"(?:^|;)\s*(?:DO|PREPARE|EXECUTE|CALL)\b", re.IGNORECASE)
_SQL_DROP_TABLE = re.compile(
    rf"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({_SQL_IDENTIFIER}(?:\s*,\s*{_SQL_IDENTIFIER})*)",
    re.IGNORECASE,
)
_SQL_ALTER_TABLE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({_SQL_IDENTIFIER})\s+([^;]*)",
    re.IGNORECASE,
)
_SQL_DROP_COLUMN = re.compile(
    rf"\bDROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(?!(?:INDEX|KEY|CONSTRAINT|PRIMARY|FOREIGN|"
    rf"CHECK|DEFAULT|NOT|PARTITION|EXPRESSION|IDENTITY|SYSTEM)\b)({_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
# The name of an operation the walk can't follow: `getattr(op, name)(...)` with a
# name it can't read, or `op` handed to a function it has no definition for.
_DYNAMIC_OPERATION = "<dynamic operation>"
# Builtins that look at `op` without running anything (`getattr(op, "x")` is followed
# as the call it returns).
_INSPECTING_BUILTINS = frozenset({"getattr", "hasattr", "isinstance"})
# A table or column name the lint could not resolve. It never identifies an object:
# operations on it record nothing, and a drop of it is reported.
_UNRESOLVED = "?"


@dataclass(frozen=True)
class _Op:
    """One call on a migration's ``upgrade()`` path, in source order.

    :param name: The called attribute or function name, such as ``drop_column``.
    :param call: The call node.
    :param table: The table it targets, ``"?"`` when the name isn't a literal.
    :param batch: Whether it runs on a ``batch_alter_table`` receiver.
    :param line: First line of the statement that makes the call, where a
        suppression comment goes.
    :param names: Module constants and the enclosing helpers' bound parameters, to
        resolve the call's other arguments.
    :param conditional: Whether the call sits under an ``if``, loop, ``try`` or
        ``match`` (directly or through the helpers that lead to it), so it may not
        run on every engine.
    :param path: The ``if``/``match`` arms the call sits in, outermost first, as
        ``(branch, arm)`` pairs. Each branch is numbered where the walk enters it, so a
        helper called twice gets new numbers; two calls with a branch in common but
        different arms never both run.
    """

    name: str
    call: ast.Call
    table: str
    batch: bool
    line: int
    names: Mapping[str, str | None] = field(default_factory=dict)
    conditional: bool = False
    path: tuple[tuple[int, int], ...] = ()


def _exclusive(first: _Op, second: _Op) -> bool:
    """Whether the two calls sit in different arms of one ``if`` or ``match``, so no
    engine runs both. A ``try`` body and its handlers are not exclusive: the body can
    run part way, then a handler."""
    arms = dict(first.path)
    return any(arms.get(branch, arm) != arm for branch, arm in second.path)


# Statements whose body may not run, or may run more than once, on a given engine.
_BRANCHING = (
    ast.If,
    ast.IfExp,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.TryStar,
    ast.Match,
    ast.BoolOp,
)


def _operations(migration: _Migration) -> list[_Op]:
    """Every call that ``upgrade()`` makes, in source order.

    A call to a module-level function, or to a function defined in the calling
    function, is followed into its body at the call site, with its parameters bound
    to the call's literal arguments. Its other names resolve where Python resolves
    them: a module-level function sees the module's constants, never its caller's
    locals; a nested function sees the function that defines it. A parameter the
    call doesn't bind to a literal resolves to nothing, so its operations target
    ``"?"``. A function that nothing on the path calls, and ``downgrade()``, are not
    followed.
    """
    strings = _module_strings(migration.tree)
    # `drop = op.drop_table` (or `from alembic.op import drop_table as drop`) makes a
    # bare name call an Alembic operation.
    aliases: dict[str, str] = {}
    for node in ast.walk(migration.tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "op"
        ):
            aliases[node.targets[0].id] = node.value.attr
        elif isinstance(node, ast.ImportFrom) and node.module == "alembic.op":
            for item in node.names:
                aliases[item.asname or item.name] = item.name
    # Each callable name maps to its definition, the names it closes over, and the
    # functions visible where it is defined.
    module_functions: dict[str, Any] = {}
    for node in migration.tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            module_functions[node.name] = (node, strings, module_functions)
    # `cleanup = _cleanup` at module level, bound once, calls the same function.
    module_counts, _ = _bindings(migration.tree.body)
    for name, value in _single_assignments(migration.tree.body, module_counts).items():
        if isinstance(value, ast.Name) and value.id in module_functions:
            module_functions[name] = module_functions[value.id]
    found: list[_Op] = []
    depth = [0]  # How many branches, loops and `try` blocks enclose the current node.
    path: list[tuple[int, int]] = []  # The `if`/`match` arms enclosing the current node.
    branches = itertools.count()

    def run(
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        stack: tuple[str, ...],
        names: Mapping[str, str | None],
        visible: Mapping[str, Any],
    ) -> None:
        scope: dict[str, Any] = dict(visible)
        batches: dict[str, str] = {}
        # Every name the function binds is local throughout it, so it shadows the
        # module and caller names from the start; only a name bound exactly once, by
        # a plain top-level assignment, takes a value (when that assignment runs).
        counts, declared = _bindings(function.body)
        arguments = function.args
        parameters = {
            item.arg
            for item in (
                *arguments.posonlyargs,
                *arguments.args,
                *arguments.kwonlyargs,
                arguments.vararg,
                arguments.kwarg,
            )
            if item is not None
        }
        local = dict(names)
        for name in (*counts, *declared):
            local[name] = None
        single = frozenset(
            name
            for name in _single_assignments(function.body, counts)
            if name not in declared and name not in parameters
        )
        body(function.body, scope, batches, stack, local, single)

    def body(
        statements: list[ast.stmt],
        scope: dict[str, Any],
        batches: dict[str, str],
        stack: tuple[str, ...],
        names: dict[str, str | None],
        single: frozenset[str],
    ) -> None:
        for statement in statements:
            visit(statement, statement, scope, batches, stack, names, single)

    def visit(
        node: ast.AST,
        statement: ast.stmt,
        scope: dict[str, Any],
        batches: dict[str, str],
        stack: tuple[str, ...],
        names: dict[str, str | None],
        single: frozenset[str],
    ) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            # Defined here and followed only when called; it closes over this
            # function's names (the live mapping, as a Python closure does).
            scope[node.name] = (node, names, scope)
            return
        if isinstance(node, ast.ClassDef | ast.Lambda):
            return
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                visit(item.context_expr, node, scope, batches, stack, names, single)
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and _call_name(call) == "batch_alter_table"
                    and isinstance(item.optional_vars, ast.Name)
                ):
                    table = _string(_argument(call, 0, "table_name"), names)
                    batches[item.optional_vars.id] = table or _UNRESOLVED
            body(node.body, scope, batches, stack, names, single)
            return
        if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
            for target in ast.walk(node.target):
                if isinstance(target, ast.Name):
                    names[target.id] = None  # A loop variable has no single value.
        if isinstance(node, ast.If | ast.IfExp | ast.Match):
            # Alternatives: each arm gets its own path, so operations in different arms
            # are never matched as if one engine ran both.
            depth[0] += 1
            head = node.subject if isinstance(node, ast.Match) else node.test
            visit(head, statement, scope, batches, stack, names, single)
            branch = next(branches)
            if isinstance(node, ast.Match):
                arms: list[list[ast.AST]] = [
                    [*([case.guard] if case.guard is not None else []), *case.body]
                    for case in node.cases
                ]
            elif isinstance(node, ast.If):
                arms = [list(node.body), list(node.orelse)]
            else:
                arms = [[node.body], [node.orelse]]
            for arm, children in enumerate(arms):
                path.append((branch, arm))
                for child in children:
                    visit(
                        child,
                        child if isinstance(child, ast.stmt) else statement,
                        scope,
                        batches,
                        stack,
                        names,
                        single,
                    )
                path.pop()
            depth[0] -= 1
            return
        branching = isinstance(node, _BRANCHING)
        depth[0] += branching
        for child in ast.iter_child_nodes(node):
            visit(
                child,
                child if isinstance(child, ast.stmt) else statement,
                scope,
                batches,
                stack,
                names,
                single,
            )
        depth[0] -= branching
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            # Only the one plain top-level assignment of a name (`tmp = f"{column}_int"`)
            # gives it a value; every other binding leaves it unresolved.
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            plain = isinstance(node, ast.Assign | ast.AnnAssign) and len(targets) == 1
            target = targets[0]
            if (  # `cleanup = _cleanup`, bound once: calling it runs that function.
                plain
                and isinstance(target, ast.Name)
                and target.id in single
                and isinstance(node.value, ast.Name)
                and node.value.id in scope
            ):
                scope[target.id] = scope[node.value.id]
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name):
                        names[item.id] = (
                            _string(node.value, names)
                            if plain and item is target and item.id in single
                            else None
                        )
            return
        if not isinstance(node, ast.Call):
            return

        def handles_operations(item: ast.AST) -> bool:
            return isinstance(item, ast.Name) and (item.id == "op" or item.id in batches)

        name = _call_name(node)
        if name is None:
            func = node.func
            if (  # getattr(op, <name the walk can't read>)(...)
                isinstance(func, ast.Call)
                and isinstance(func.func, ast.Name)
                and func.func.id == "getattr"
                and func.args
                and handles_operations(func.args[0])
            ):
                found.append(
                    _Op(
                        _DYNAMIC_OPERATION,
                        node,
                        _UNRESOLVED,
                        False,
                        statement.lineno,
                        conditional=depth[0] > 0,
                        path=tuple(path),
                    )
                )
            return
        if isinstance(node.func, ast.Name) and name not in scope:
            name = aliases.get(name, name)
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
        receiver_name = receiver.id if isinstance(receiver, ast.Name) else ""
        if receiver_name in batches:
            found.append(
                _Op(
                    name,
                    node,
                    batches[receiver_name],
                    True,
                    statement.lineno,
                    dict(names),
                    depth[0] > 0,
                    tuple(path),
                )
            )
        else:
            position, keyword = _TABLE_ARGUMENT.get(name, (0, "table_name"))
            table = _string(_argument(node, position, keyword), names) or _UNRESOLVED
            found.append(
                _Op(
                    name,
                    node,
                    table,
                    False,
                    statement.lineno,
                    dict(names),
                    depth[0] > 0,
                    tuple(path),
                )
            )
        if isinstance(node.func, ast.Name) and name not in stack and name != "downgrade":
            definition = scope.get(name)
            if definition is not None:
                callee, environment, visible = definition
                run(callee, (*stack, name), _bind(callee, node, names, environment), visible)
            elif name not in _INSPECTING_BUILTINS and any(
                handles_operations(item)
                for item in (*node.args, *(keyword.value for keyword in node.keywords))
            ):
                # `op` handed to a function defined elsewhere, which the walk can't follow.
                found.append(
                    _Op(
                        _DYNAMIC_OPERATION,
                        node,
                        _UNRESOLVED,
                        False,
                        statement.lineno,
                        conditional=depth[0] > 0,
                        path=tuple(path),
                    )
                )

    upgrade = module_functions.get("upgrade")
    if upgrade is not None:
        run(upgrade[0], ("upgrade",), strings, module_functions)
    return found


def _bind(
    callee: ast.FunctionDef | ast.AsyncFunctionDef,
    call: ast.Call,
    names: Mapping[str, str | None],
    environment: Mapping[str, str | None],
) -> dict[str, str | None]:
    """The names inside ``callee`` when ``call`` runs it.

    Arguments resolve in the caller's ``names``; everything else in ``environment``,
    the scope that defines ``callee`` (module constants for a module-level function).
    A parameter the call passes a non-literal to, or leaves to a non-literal default,
    or that a ``*args``/``**kwargs`` spread might fill, maps to None, shadowing any
    outer name.
    """
    arguments = callee.args
    positional = [*arguments.posonlyargs, *arguments.args]
    values: dict[str, str | None] = {}
    for parameter, default in zip(
        positional[len(positional) - len(arguments.defaults) :], arguments.defaults, strict=True
    ):
        values[parameter.arg] = _string(default, environment)
    for parameter, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        if default is not None:
            values[parameter.arg] = _string(default, environment)
    spread = any(isinstance(item, ast.Starred) for item in call.args) or any(
        item.arg is None for item in call.keywords
    )
    for parameter, value in zip(positional, call.args, strict=False):
        values[parameter.arg] = None if spread else _string(value, names)
    for item in call.keywords:
        if item.arg is not None:
            values[item.arg] = _string(item.value, names)
    every = [parameter.arg for parameter in (*positional, *arguments.kwonlyargs)]
    every += [item.arg for item in (arguments.vararg, arguments.kwarg) if item is not None]
    bound = {**environment}
    bound.update({parameter: None if spread else values.get(parameter) for parameter in every})
    return bound


def _deprecated(name: str) -> bool:
    """Whether a rename target marks the object as deprecated, such as ``body_deprecated``."""
    return "deprecated" in name.lower()


def _column_name(call: ast.Call, names: Mapping[str, str | None]) -> str | None:
    """The name of an ``sa.Column("name", ...)`` call, if it is one."""
    if _call_name(call) != "Column" or not call.args:
        return None
    return _string(call.args[0], names)


def _added_column(op: _Op) -> str | None:
    """The column an ``add_column`` adds, ``"?"`` if unresolved, None if not a column."""
    column = _argument(op.call, 0 if op.batch else 1, "column")
    if not isinstance(column, ast.Call):
        return None
    return _column_name(column, op.names) or _UNRESOLVED


def _dropped_column(op: _Op) -> str:
    column = _argument(op.call, 0 if op.batch else 1, "column_name")
    return _string(column, op.names) or _UNRESOLVED


def _renamed_column(op: _Op) -> tuple[str, str] | None:
    """``(old, new)`` for an ``alter_column`` that renames, else None."""
    new_node = next(
        (item.value for item in op.call.keywords if item.arg == "new_column_name"), None
    )
    if new_node is None:
        return None
    old = _string(_argument(op.call, 0 if op.batch else 1, "column_name"), op.names)
    return old or _UNRESOLVED, _string(new_node, op.names) or _UNRESOLVED


def _source(node: ast.AST | None) -> str:
    """The node's source text on one line, which identifies an otherwise unnamed finding."""
    return " ".join(ast.unparse(node).split()) if node is not None else ""


def _resolved(*names: str) -> bool:
    return _UNRESOLVED not in names


# Calls that return their SQL text unchanged for running: `text(...).bindparams(...)`.
_SQL_TEXT_WRAPPERS = frozenset({"bindparams", "execution_options", "columns"})
# SQLAlchemy statements built as expressions (`sa.update(t).where(...)`), which can't
# drop or rename anything. Any other expression the check can't read is reported.
_SQL_CONSTRUCTS = frozenset({"update", "insert", "delete", "select"})


def _sql_argument(call: ast.Call) -> ast.AST | None:
    """The SQL an ``execute``/``exec_driver_sql`` call runs: Alembic's ``sqltext=``,
    SQLAlchemy's ``statement=``, or the first positional argument."""
    for item in call.keywords:
        if item.arg in ("sqltext", "statement"):
            return item.value
    return call.args[0] if call.args else None


def _sql_text(node: ast.AST | None, strings: Mapping[str, str | None]) -> str | None:
    """The SQL text a call runs, or None when the check can't read it.

    Read: a resolvable string or an f-string whose parts all resolve, ``text(...)`` or
    ``DDL(...)`` of one, and those followed by ``.bindparams()``,
    ``.execution_options()`` or ``.columns()``. MySQL executable comments are unwrapped.
    Not read: a string with a backslash-escaped quote, whose end differs by engine, and
    one that runs a block, a prepared statement or a procedure (``DO``, ``PREPARE``,
    ``EXECUTE``, ``CALL``).
    """
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SQL_TEXT_WRAPPERS
    ):
        node = node.func.value
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name == "text":
            node = _argument(node, 0, "text")
        elif name == "DDL":
            node = _argument(node, 0, "statement")
        else:
            return None
    # An f-string reads only when every part resolves (`_string` returns None otherwise).
    text = _string(node, strings)
    if text is None:
        return None
    text = _SQL_EXECUTABLE_COMMENT.sub(lambda match: f" {match.group(1)} ", text)
    if _SQL_AMBIGUOUS_ESCAPE.search(text):
        return None
    if _SQL_HIDDEN_STATEMENT.search(_SQL_LITERALS.sub(" ", text)):
        return None
    return text


def _is_core_construct(node: ast.AST | None) -> bool:
    """Whether ``node`` is a SQLAlchemy statement expression (``sa.update(t)...``,
    ``t.delete().where(...)``) rather than SQL text."""
    while isinstance(node, ast.Call):
        if _call_name(node) in _SQL_CONSTRUCTS:
            return True
        if not isinstance(node.func, ast.Attribute):
            return False
        node = node.func.value
    return False


_SQL_DROP_WORD = re.compile(r"\bDROP\s+(\w+)", re.IGNORECASE)
# What may follow DROP and is either read by the rules above or drops no data.
_SQL_DROP_KNOWN = frozenset(
    {
        "TABLE",
        "COLUMN",
        "INDEX",
        "KEY",
        "CONSTRAINT",
        "DEFAULT",
        "NOT",
        "PRIMARY",
        "FOREIGN",
        "CHECK",
        "IDENTITY",
        "EXPRESSION",
        "VIEW",
        "TRIGGER",
        "FUNCTION",
        "PROCEDURE",
        "SEQUENCE",
        "TYPE",
    }
)
# Inside `ALTER TABLE`, other words after DROP are a column name, except these.
_SQL_ALTER_DROP_OTHER = frozenset({"PARTITION", "SUBPARTITION", "PERIOD", "SYSTEM"})


def _sql_unclassified_drop(sql: str) -> bool:
    """Whether the SQL drops something none of the rules can classify, such as
    ``DROP TEMPORARY TABLE``, ``DROP SCHEMA`` or ``ALTER TABLE ... DROP PARTITION``."""
    clean = _SQL_LITERALS.sub(" ", sql)
    clauses = [match.span(2) for match in _SQL_ALTER_TABLE.finditer(clean)]
    for match in _SQL_DROP_WORD.finditer(clean):
        word = match.group(1).upper()
        if word in _SQL_DROP_KNOWN:
            continue
        in_alter = any(start <= match.start() < end for start, end in clauses)
        if in_alter and word not in _SQL_ALTER_DROP_OTHER:
            continue  # `ALTER TABLE t DROP body`: a column drop the rules read.
        return True
    return False


def _sql_name(identifier: str) -> str:
    """A table or column name from SQL text: unquoted, schema dropped, ``"?"`` if spliced."""
    name = identifier.split(".")[-1].strip('`"')
    return _UNRESOLVED if "?" in name or not name else name


def _sql_drops(sql: str) -> Iterator[tuple[str, str]]:
    """``(table, column)`` for each table (column ``""``) or column the SQL drops."""
    clean = _SQL_LITERALS.sub(" ", sql)
    for match in _SQL_DROP_TABLE.finditer(clean):
        for identifier in match.group(1).split(","):
            yield _sql_name(identifier.strip()), ""
    for match in _SQL_ALTER_TABLE.finditer(clean):
        table = _sql_name(match.group(1))
        for column in _SQL_DROP_COLUMN.finditer(match.group(2)):
            yield table, _sql_name(column.group(1))


_SQL_RENAME_TABLE = re.compile(
    rf"\bRENAME\s+TABLE\s+({_SQL_IDENTIFIER}\s+TO\s+{_SQL_IDENTIFIER}"
    rf"(?:\s*,\s*{_SQL_IDENTIFIER}\s+TO\s+{_SQL_IDENTIFIER})*)",
    re.IGNORECASE,
)
_SQL_RENAME_PAIR = re.compile(rf"({_SQL_IDENTIFIER})\s+TO\s+({_SQL_IDENTIFIER})", re.IGNORECASE)
_SQL_RENAME_TO = re.compile(rf"\bRENAME\s+(?:TO|AS)\s+({_SQL_IDENTIFIER})", re.IGNORECASE)
_SQL_RENAME_COLUMN = re.compile(
    rf"\bRENAME\s+(?:COLUMN\s+)?(?!(?:TO|AS|INDEX|KEY|CONSTRAINT)\b)({_SQL_IDENTIFIER})"
    rf"\s+TO\s+({_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
_SQL_CHANGE_COLUMN = re.compile(
    rf"\bCHANGE\s+(?:COLUMN\s+)?({_SQL_IDENTIFIER})\s+({_SQL_IDENTIFIER})", re.IGNORECASE
)
# A rename the patterns above read; `RENAME INDEX`/`KEY`/`CONSTRAINT` rename no table or
# column, and `ALTER INDEX|SEQUENCE|VIEW|TYPE ... RENAME` statements are skipped.
_SQL_RENAME_KEYWORD = re.compile(r"\bRENAME\b(?!\s+(?:INDEX|KEY|CONSTRAINT)\b)", re.IGNORECASE)
_SQL_CHANGE_KEYWORD = re.compile(r"\bCHANGE\b", re.IGNORECASE)
_SQL_OTHER_ALTER = re.compile(r"^\s*ALTER\s+(?:INDEX|SEQUENCE|VIEW|TYPE)\b", re.IGNORECASE)
_SQL_PRIMARY_KEY_CHANGE = re.compile(
    r"\b(?:ADD|DROP)\s+(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\b", re.IGNORECASE
)
_SQL_FOREIGN_KEY = re.compile(r"\b(?:FOREIGN\s+KEY|REFERENCES)\b", re.IGNORECASE)
_SQL_CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?P<temporary>TEMPORARY\s+)?TABLE\s+(?P<reuse>IF\s+NOT\s+EXISTS\s+)?"
    rf"(?P<name>{_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
_SQL_ADD_COLUMN = re.compile(
    r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?!(?:INDEX|KEY|CONSTRAINT|PRIMARY|"
    rf"FOREIGN|UNIQUE|CHECK|FULLTEXT|SPATIAL|PARTITION|PERIOD|SYSTEM)\b)({_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
_SQL_REFERENCES = re.compile(rf"\bREFERENCES\s+({_SQL_IDENTIFIER})", re.IGNORECASE)


def _sql_renames(sql: str) -> tuple[list[tuple[str, str]], set[str], bool]:
    """Rename targets in the SQL, as ``(table, "")`` or ``(table, column)``; the tables a
    table rename starts from; and whether some ``RENAME``/``CHANGE`` could not be read
    (so no drop here counts as staged)."""
    targets: list[tuple[str, str]] = []
    sources: set[str] = set()
    unreadable = False
    for statement in _SQL_LITERALS.sub(" ", sql).split(";"):
        if _SQL_OTHER_ALTER.match(statement):
            continue
        expected = len(_SQL_RENAME_KEYWORD.findall(statement))
        read = 0
        for match in _SQL_RENAME_TABLE.finditer(statement):
            read += 1
            for pair in _SQL_RENAME_PAIR.finditer(match.group(1)):
                sources.add(_sql_name(pair.group(1)))
                targets.append((_sql_name(pair.group(2)), ""))
        for match in _SQL_ALTER_TABLE.finditer(statement):
            table, clause = _sql_name(match.group(1)), match.group(2)
            expected += len(_SQL_CHANGE_KEYWORD.findall(clause))
            for rename in _SQL_RENAME_TO.finditer(clause):
                read += 1
                sources.add(table)
                targets.append((_sql_name(rename.group(1)), ""))
            for pattern in (_SQL_RENAME_COLUMN, _SQL_CHANGE_COLUMN):
                for rename in pattern.finditer(clause):
                    read += 1
                    targets.append((table, _sql_name(rename.group(2))))
        unreadable = unreadable or read < expected
    return targets, sources, unreadable


_SQL_DROP_CONSTRAINT = re.compile(
    rf"\bDROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?({_SQL_IDENTIFIER})", re.IGNORECASE
)


def _sql_primary_key_tables(sql: str, primary_key_names: Mapping[str, str]) -> Iterator[str]:
    """Tables whose primary key an ``ALTER TABLE`` adds or drops, including a
    PostgreSQL ``DROP CONSTRAINT`` that names the table's primary key."""
    for match in _SQL_ALTER_TABLE.finditer(_SQL_LITERALS.sub(" ", sql)):
        table, clause = _sql_name(match.group(1)), match.group(2)
        if _SQL_PRIMARY_KEY_CHANGE.search(clause) or any(
            _is_primary_key_name(table, _sql_name(drop.group(1)), primary_key_names)
            for drop in _SQL_DROP_CONSTRAINT.finditer(clause)
        ):
            yield table


def _is_primary_key_name(table: str, name: str, primary_key_names: Mapping[str, str]) -> bool:
    """Whether ``name`` is ``table``'s primary-key constraint: PostgreSQL's default
    ``<table>_pkey``, the ``pk_<table>`` convention, or the name the model declares."""
    if not _resolved(table, name):
        return False
    lowered = name.lower()
    declared = primary_key_names.get(table)
    return lowered in {f"{table.lower()}_pkey", f"pk_{table.lower()}"} or (
        declared is not None and lowered == declared.lower()
    )


@functools.cache
def _model_primary_key_names() -> dict[str, str]:
    """Primary-key constraint names the models declare, by table."""
    import omnigent.db  # noqa: F401  # Registers every model on the two metadatas.
    from omnigent.db.db_models import ConversationBase, OmnigentBase

    return {
        table.name: table.primary_key.name
        for metadata in (OmnigentBase.metadata, ConversationBase.metadata)
        for table in metadata.sorted_tables
        if isinstance(table.primary_key.name, str)
    }


_SQL_DROP_INDEX = re.compile(
    rf"\bDROP\s+(?:INDEX|KEY)\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?({_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
_SQL_CREATE_INDEX = re.compile(
    rf"\b(?:CREATE\s+(?:UNIQUE\s+)?INDEX|ADD\s+(?:UNIQUE\s+)?(?:INDEX|KEY))\s+"
    rf"(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?({_SQL_IDENTIFIER})",
    re.IGNORECASE,
)


def _sql_indexes(sql: str, pattern: re.Pattern[str]) -> Iterator[str]:
    """Index names that ``pattern`` (a drop or a create) finds in the SQL text."""
    for match in pattern.finditer(_SQL_LITERALS.sub(" ", sql)):
        name = _sql_name(match.group(1))
        if name.upper() not in {"ON", "IF"}:
            yield name


def migration_violations(
    sources: dict[str, str],
    checked: Iterable[str],
    primary_key_names: Mapping[str, str] | None = None,
) -> list[Violation]:
    """Change-safety findings in the ``upgrade()`` path of each ``checked`` migration.

    Each migration is judged on its own, so no state carries between migrations or
    between alternative branches of one (`if dialect == "mysql": ... else: ...`):

    * A drop of a table or column is staged only when its name contains
      ``deprecated`` and this migration renames nothing into that name (the rename
      happened in an earlier migration). Renames count whether written as Alembic
      operations or raw SQL; an unresolved name, or a rename this migration makes
      that can't be read, leaves every drop here unstaged. A column swap inside one
      migration, and creating then dropping an object in one migration, are unstaged
      drops too.
    * Recreating an index under a name this migration also drops, where one engine
      can run both (not in different arms of one ``if`` or ``match``), is an in-place
      change; an extension goes under a new name.

    :param sources: Migration sources by path.
    :param checked: Paths of the migrations to report on.
    :param primary_key_names: Primary-key constraint names by table; the models' by
        default.
    """
    if primary_key_names is None:
        primary_key_names = _model_primary_key_names()
    found: list[Violation] = []
    for path in dict.fromkeys(checked):
        if path in sources:
            found.extend(
                _migration_findings(_parse_migration(path, sources[path]), primary_key_names)
            )
    return found


def _drop_message(kind: str, how: str = "") -> str:
    return (
        f"drops a {kind}{how} whose name does not mark it deprecated by an earlier "
        "migration. Rename it first (to a name containing `deprecated`, such as "
        "`<name>_deprecated`), observe the deployment, then drop it in a later migration "
        f"({GUIDE} > Deployment practices)."
    )


def _fold(item: Any) -> Any:
    """A name, or a tuple of names, compared without case: MySQL and PostgreSQL match
    unquoted identifiers case-insensitively, so `NOTES_DEPRECATED` is `notes_deprecated`."""
    return item.lower() if isinstance(item, str) else tuple(part.lower() for part in item)


class _FoldedSet(set[Any]):
    """A set of names (or tuples of names) that adds and tests them without case."""

    def add(self, item: Any) -> None:
        super().add(_fold(item))

    def update(self, *items: Iterable[Any]) -> None:
        for group in items:
            for item in group:
                self.add(item)

    def __contains__(self, item: object) -> bool:
        return super().__contains__(_fold(item))


def _migration_findings(
    migration: _Migration, primary_key_names: Mapping[str, str]
) -> Iterator[Violation]:
    """The findings of one migration's ``upgrade()`` path, in source order."""
    operations = _operations(migration)
    # Renames first, whatever their position: renaming into a name and dropping it in
    # one migration skips the observation period in either order.
    renamed_tables: set[str] = _FoldedSet()
    renamed_columns: set[tuple[str, str]] = _FoldedSet()
    # Both ends of each table rename here: a drop on either can't be matched to an
    # earlier column rename, so it is never staged.
    table_rename_ends: set[str] = _FoldedSet()
    rename_unreadable = False
    # Tables this migration creates on every path, whose primary key it may still shape.
    created_tables: set[str] = _FoldedSet()
    # Every table (column "") and column this migration creates or adds, with where:
    # dropping one later on a path that can follow it is never a staged drop.
    created_objects: list[tuple[str, str, int, _Op]] = []
    for position, op in enumerate(operations):
        if op.name == "create_table":
            created_objects.append((op.table, "", position, op))
            for argument in op.call.args[1:]:
                if isinstance(argument, ast.Call):
                    column = _column_name(argument, op.names)
                    if column is not None:
                        created_objects.append((op.table, column or _UNRESOLVED, position, op))
        elif op.name == "add_column":
            column = _added_column(op)
            if column is not None:
                created_objects.append((op.table, column, position, op))
        if op.name == "rename_table":
            old = _string(_argument(op.call, 0, "old_table_name"), op.names) or _UNRESOLVED
            new = _string(_argument(op.call, 1, "new_table_name"), op.names) or _UNRESOLVED
            renamed_tables.add(new)
            table_rename_ends.update((old, new))
        elif op.name == "alter_column":
            renamed = _renamed_column(op)
            if renamed is not None:
                renamed_columns.add((op.table, renamed[1]))
        elif (
            op.name == "create_table"
            and not op.conditional
            and _resolved(op.table)
            and not _may_reuse_table(op.call)
        ):
            created_tables.add(op.table)
        elif op.name == _DYNAMIC_OPERATION:
            rename_unreadable = True  # An operation the check can't name may rename.
        elif op.name in _SQL_CALLS:
            statement = _sql_argument(op.call)
            text = _sql_text(statement, op.names)
            if text is None and statement is not None and not _is_core_construct(statement):
                rename_unreadable = True  # SQL the check can't read may rename anything.
            sql = text or ""
            targets, sources, unreadable = _sql_renames(sql)
            rename_unreadable = rename_unreadable or unreadable
            table_rename_ends.update(sources)
            for table, column in targets:
                if column:
                    renamed_columns.add((table, column))
                else:
                    renamed_tables.add(table)
                    table_rename_ends.add(table)
            clean = _SQL_LITERALS.sub(" ", sql)
            for match in _SQL_CREATE_TABLE.finditer(clean):
                created_objects.append((_sql_name(match.group("name")), "", position, op))
                # `IF NOT EXISTS` may keep an existing table; a temporary one shadows it.
                if (
                    not op.conditional
                    and not match.group("reuse")
                    and not match.group("temporary")
                ):
                    created_tables.add(_sql_name(match.group("name")))
            for match in _SQL_ALTER_TABLE.finditer(clean):
                for added in _SQL_ADD_COLUMN.finditer(match.group(2)):
                    created_objects.append(
                        (_sql_name(match.group(1)), _sql_name(added.group(1)), position, op)
                    )
    rename_unreadable = rename_unreadable or _UNRESOLVED in table_rename_ends
    rename_unreadable = rename_unreadable or any(
        column == _UNRESOLVED for _, column in renamed_columns
    )

    # (table, name); a raw SQL drop or create whose table isn't read uses "?", which
    # matches any table.
    dropped_indexes: list[tuple[str, str, _Op]] = []
    created_indexes: list[tuple[str, str, _Op]] = []
    primary_key_tables: set[str] = _FoldedSet()

    def violation(
        rule: str, op: _Op, table: str, item: str, message: str, detail: str = ""
    ) -> Violation:
        return Violation(rule, table, item, message, migration.name, op.line, detail)

    def table_drop_staged(table: str) -> bool:
        if not _resolved(table) or rename_unreadable or table in table_rename_ends:
            return False
        return _deprecated(table) and table not in renamed_tables

    def column_drop_staged(table: str, column: str) -> bool:
        if not _resolved(table, column) or rename_unreadable or table in table_rename_ends:
            return False
        renamed_here = (table, column) in renamed_columns or (
            _UNRESOLVED,
            column,
        ) in renamed_columns
        return _deprecated(column) and not renamed_here

    def created_here(table: str, column: str, position: int, op: _Op) -> bool:
        """Whether this migration creates the dropped table (``column`` ``""``) or adds the
        dropped column earlier, on a path the drop can follow."""

        def same(created: str, dropped: str) -> bool:
            return _UNRESOLVED in (created, dropped) or _fold(created) == _fold(dropped)

        return any(
            earlier <= position
            and not _exclusive(earlier_op, op)
            and same(created_table, table)
            and (
                created_column == ""
                if not column
                else bool(created_column) and same(created_column, column)
            )
            for created_table, created_column, earlier, earlier_op in created_objects
        )

    def created_drop(op: _Op, table: str, column: str, how: str = "") -> Violation:
        kind = "column" if column else "table"
        made = "adds" if column else "creates"
        return violation(
            "db-rename-before-drop",
            op,
            table,
            column,
            f"drops a {kind}{how} that this migration {made}. A `deprecated` name stages "
            "only a drop renamed by an earlier, deployed migration; drop it in a later "
            f"migration, or don't create it ({GUIDE} > Deployment practices).",
        )

    def primary_key_change(op: _Op, table: str) -> Iterator[Violation]:
        if table in created_tables or table in primary_key_tables:
            return  # A new table's key, or the other half of one drop-and-create change.
        primary_key_tables.add(table)
        yield violation(
            "db-primary-key-change",
            op,
            table,
            "",
            "changes an existing table's primary key. Lookups by the old key lose "
            "their index; keep a secondary index that leads with the old key columns "
            f"and explain the rollout in the PR ({GUIDE} > Primary keys).",
        )

    for position, op in enumerate(operations):
        table = op.table
        if op.name == "drop_table" and not op.batch:
            if created_here(table, "", position, op):
                yield created_drop(op, table, "")
            elif not table_drop_staged(table):
                yield violation("db-rename-before-drop", op, table, "", _drop_message("table"))
        elif op.name == "drop_column":
            column = _dropped_column(op)
            if created_here(table, column, position, op):
                yield created_drop(op, table, column)
            elif not column_drop_staged(table, column):
                yield violation(
                    "db-rename-before-drop", op, table, column, _drop_message("column")
                )
        elif op.name == "drop_index":
            name = _string(_argument(op.call, 0, "index_name"), op.names)
            if name:
                dropped_indexes.append((table, name, op))
        elif op.name == "create_index":
            name = _string(_argument(op.call, 0, "index_name"), op.names)
            if name:
                created_indexes.append((name, table, op))
        elif _changes_primary_key(op, primary_key_names):
            yield from primary_key_change(op, table)
        elif op.name == "create_foreign_key":
            yield violation(
                "db-no-foreign-keys",
                op,
                table,
                "",
                "adds a foreign key. Keep the relationship in bounded application operations "
                f"({GUIDE} > Types and constraints).",
                _source(op.call),
            )
        elif op.name in ("ForeignKey", "ForeignKeyConstraint"):
            yield violation(
                "db-no-foreign-keys",
                op,
                "?",
                "",
                "declares a foreign key. Keep the relationship in bounded application "
                f"operations ({GUIDE} > Types and constraints).",
                _source(op.call),
            )
        elif op.name == _DYNAMIC_OPERATION:
            yield violation(
                "db-unchecked-sql",
                op,
                "?",
                "",
                "runs a migration operation the check cannot name (an Alembic operation "
                "looked up at run time, or `op` passed to code the check doesn't follow). "
                "Call the operation directly, or suppress this with a reason after "
                "confirming it drops, renames and creates nothing the rules cover "
                f"({GUIDE} > Deployment practices).",
                _source(op.call),
            )
        elif op.name in _SQL_CALLS:
            statement = _sql_argument(op.call)
            sql = _sql_text(statement, op.names)
            if sql is None:
                if statement is not None and not _is_core_construct(statement):
                    yield violation(
                        "db-unchecked-sql",
                        op,
                        "?",
                        "",
                        "runs SQL the check cannot read. Resolve it to a constant, or suppress "
                        "this with a reason after confirming it drops, renames and creates "
                        f"nothing the rules cover ({GUIDE} > Deployment practices).",
                        _source(statement),
                    )
                continue
            if _sql_unclassified_drop(sql):
                yield violation(
                    "db-unchecked-sql",
                    op,
                    "?",
                    "",
                    "drops something in raw SQL the check cannot classify (such as a "
                    "temporary table, a schema or a partition). Confirm no data is lost "
                    "and suppress this with a reason, or use an Alembic operation "
                    f"({GUIDE} > Deployment practices).",
                    " ".join(sql.split()),
                )
            # Raw `DROP TABLE` / `ALTER TABLE ... DROP COLUMN` follow the same staging.
            for dropped_table, dropped_column in _sql_drops(sql):
                if created_here(dropped_table, dropped_column, position, op):
                    yield created_drop(op, dropped_table, dropped_column, " in raw SQL")
                    continue
                staged = (
                    column_drop_staged(dropped_table, dropped_column)
                    if dropped_column
                    else table_drop_staged(dropped_table)
                )
                if not staged:
                    kind = "column" if dropped_column else "table"
                    yield violation(
                        "db-rename-before-drop",
                        op,
                        dropped_table,
                        dropped_column,
                        _drop_message(kind, " in raw SQL"),
                    )
            for key_table in _sql_primary_key_tables(sql, primary_key_names):
                yield from primary_key_change(op, key_table)
            code = _SQL_NOISE.sub(" ", sql)
            # One finding per reference, so an edit that adds a foreign key to an
            # existing statement is reported.
            references = [_sql_name(item.group(1)) for item in _SQL_REFERENCES.finditer(code)]
            if not references and _SQL_FOREIGN_KEY.search(code):
                references = [_UNRESOLVED]
            for referenced in references:
                yield violation(
                    "db-no-foreign-keys",
                    op,
                    "?",
                    "",
                    "declares a foreign key in raw SQL. Keep the relationship in bounded "
                    f"application operations ({GUIDE} > Types and constraints).",
                    f"references {referenced}",
                )
            dropped_indexes.extend(
                (_UNRESOLVED, name, op) for name in _sql_indexes(sql, _SQL_DROP_INDEX)
            )
            created_indexes.extend(
                (name, _UNRESOLVED, op) for name in _sql_indexes(sql, _SQL_CREATE_INDEX)
            )
            # One finding per routine, named, so an edit that adds a routine to an
            # existing statement is reported.
            for match in _STORED_ROUTINE.finditer(code):
                kind = match.group(1).lower()
                routine = _sql_name(match.group(2) or "")
                yield violation(
                    "db-no-stored-procedures",
                    op,
                    "?",
                    "",
                    f"creates a stored {kind} (`{routine}`). Keep the logic in the "
                    f"application data-access layer ({GUIDE} > Stored procedures).",
                    f"{kind} {_fold(routine)}",
                )
    for name, table, op in created_indexes:
        if any(
            _fold(dropped) == _fold(name)
            and (_fold(dropped_table) == _fold(table) or _UNRESOLVED in (dropped_table, table))
            and not _exclusive(dropped_op, op)
            for dropped_table, dropped, dropped_op in dropped_indexes
        ):
            yield violation(
                "db-index-changed-in-place",
                op,
                table,
                name,
                "recreates an index under a name this migration drops. Create the changed "
                "index under a new name, move the queries and hints to it, then retire the "
                f"old one through the staged process ({GUIDE} > Secondary indexes).",
            )


def _may_reuse_table(call: ast.Call) -> bool:
    """Whether ``create_table`` may leave an existing table in place
    (``if_not_exists`` set to anything but a literal False)."""
    for item in call.keywords:
        if item.arg == "if_not_exists":
            return not (isinstance(item.value, ast.Constant) and item.value.value is False)
    return False


def _changes_primary_key(op: _Op, primary_key_names: Mapping[str, str]) -> bool:
    if op.name == "create_primary_key":
        return True
    if op.name != "drop_constraint":
        return False
    if any(
        item.arg == "type_"
        and isinstance(item.value, ast.Constant)
        and item.value.value == "primary"
        for item in op.call.keywords
    ):
        return True
    name = _string(_argument(op.call, 0, "constraint_name"), op.names)
    return name is not None and _is_primary_key_name(op.table, name, primary_key_names)


# ---------------------------------------------------------------------------
# Baseline, suppression, and the repository run
# ---------------------------------------------------------------------------


def compare_with_baseline(
    found: list[Violation],
    baseline: dict[str, Any],
    tables: Iterable[str],
    migrations: Iterable[str],
) -> list[str]:
    """Render new findings, and baseline entries that no longer apply."""
    grandfathered = set(baseline.get("violations", []))
    # Only model findings are grandfathered; a checked migration is new by definition.
    model = [violation for violation in found if not _in_migrations(violation)]
    messages = [violation.render() for violation in model if violation.key not in grandfathered]
    messages += [violation.render() for violation in found if _in_migrations(violation)]
    keys = {violation.key for violation in model}
    for key in sorted(grandfathered - keys):
        messages.append(f"{BASELINE.name}: `{key}` is fixed or gone; remove it from the baseline")
    for table in sorted(set(baseline.get("existing_tables", [])) - set(tables)):
        messages.append(f"{BASELINE.name}: table `{table}` no longer exists; remove it")
    for name in sorted(set(baseline.get("existing_migrations", [])) - set(migrations)):
        messages.append(f"{BASELINE.name}: migration `{name}` no longer exists; remove it")
    return messages


def baseline_growth(baseline: dict[str, Any], base_baseline: dict[str, Any]) -> list[str]:
    """Report entries of ``baseline`` that the merge base's copy lacks.

    Grandfathering is for what predates the check; a new case is fixed, or suppressed
    on its line with a reason, never added to the baseline.
    """
    messages = []
    for section in _BASELINE_SECTIONS:
        added = set(baseline.get(section, [])) - set(base_baseline.get(section, []))
        messages += [
            f"{BASELINE.name}: `{entry}` was added to `{section}`. The baseline may only "
            "shrink: fix the case, or suppress it on its line with "
            "`# custom-lint: disable=<sub-rule> -- <reason>`"
            for entry in sorted(added)
        ]
    return messages


def edited_migration_violations(
    sources: dict[str, str], path: str, base_source: str | None
) -> list[Violation]:
    """Findings that an edit to the existing migration ``path`` adds.

    The migration is checked as edited and as it was at the merge base; only findings
    beyond the base version's are new, so an edit near old drops doesn't report them
    again. A migration absent at the merge base is new, and all of its findings count.
    """
    found = migration_violations(sources, [path])
    if base_source is None:
        return found
    # The detail names what a finding is about where table and item can't (which
    # routine, which unreadable expression), so replacing one with another is new.
    before = Counter(
        (item.rule, item.table, item.item, item.detail)
        for item in migration_violations({**sources, path: base_source}, [path])
    )
    added = []
    for item in found:
        key = (item.rule, item.table, item.item, item.detail)
        if before[key]:
            before[key] -= 1
        else:
            added.append(item)
    return added


def unexplained_suppressions(
    violations: Iterable[Violation], sources: dict[str, str]
) -> list[str]:
    """Suppressed findings whose suppression comment gives no ``-- <reason>``.

    The reason must follow the marker in the same comment that suppresses the finding;
    text elsewhere on the line, such as a string literal, does not count.
    """
    from dev.lint._framework import suppression_reasons_by_line

    reasons = {path: suppression_reasons_by_line(source) for path, source in sources.items()}
    messages = []
    for violation in violations:
        rules = reasons.get(violation.path, {}).get(violation.line, {})
        if not (rules.get(violation.rule) or rules.get(RULE_NAME)):
            messages.append(
                f"{violation.path}:{violation.line}: [{violation.rule}] the suppression needs "
                f"a reason: `# custom-lint: disable={violation.rule} -- <reason>`"
            )
    return messages


def _git(*args: str) -> str | None:
    """Output of a git command, or None when it fails (a missing ref or no repository)."""
    try:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def _merge_base() -> str | None:
    ref = os.environ.get(BASE_REF_ENV) or DEFAULT_BASE_REF
    output = _git("merge-base", ref, "HEAD")
    return output.strip() if output else None


def _base_checks(
    baseline: dict[str, Any], sources: dict[str, str], existing: set[str]
) -> tuple[list[str], list[Violation]]:
    """Baseline growth messages and findings that edits to existing migrations add."""
    base = _merge_base()
    if base is None:
        ref = os.environ.get(BASE_REF_ENV) or DEFAULT_BASE_REF
        notice = (
            f"no merge base with `{ref}`, so baseline growth and edits to existing "
            f"migrations were not checked. Fetch it, or set {BASE_REF_ENV}"
        )
        if os.environ.get(REQUIRE_BASE_ENV) == "1":
            return [f"{BASELINE.name}: {notice}."], []
        print(f"db-schema: notice: {notice}.", file=sys.stderr)
        return [], []
    messages = []
    base_baseline = _git("show", f"{base}:dev/lint/{BASELINE.name}")
    # A merge base without the baseline predates this check: everything in it is new.
    if base_baseline is not None:
        messages = baseline_growth(baseline, json.loads(base_baseline))
    # Compared with the working tree, so uncommitted edits count as well.
    changed = _git("diff", "--name-only", base, "--", MIGRATIONS_DIR.as_posix()) or ""
    found = []
    for path in sorted(set(changed.split()) & set(sources)):
        if Path(path).name in existing:
            found += edited_migration_violations(sources, path, _git("show", f"{base}:{path}"))
    return messages, found


def _in_migrations(violation: Violation) -> bool:
    return violation.path.startswith(f"{MIGRATIONS_DIR.as_posix()}/")


def _suppressed(violation: Violation, disabled: dict[str, dict[int, set[str]]]) -> bool:
    rules = disabled.get(violation.path, {}).get(violation.line, set())
    return violation.rule in rules or RULE_NAME in rules


def _definition_lines(table: Any, mapped_class: type | None) -> tuple[str, dict[str, int]]:
    """The file defining ``table`` and the line of each column, index and the table."""
    from sqlalchemy.orm.exc import UnmappedColumnError

    if mapped_class is None:
        return "", {}
    try:
        path = Path(inspect.getsourcefile(mapped_class) or "").resolve()
        source = path.read_text()
        relative = path.relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, TypeError, ValueError):
        return "", {}
    class_node = next(
        (
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ClassDef) and node.name == mapped_class.__name__
        ),
        None,
    )
    if class_node is None:
        return relative, {}
    lines = {"": class_node.lineno}
    attributes = {}
    mapper = getattr(mapped_class, "__mapper__", None)
    if mapper is not None:
        for column in table.columns:
            try:
                attributes[mapper.get_property_by_column(column).key] = column.name
            except UnmappedColumnError:
                continue
    for node in ast.walk(class_node):
        target = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target = node.target.id
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
        if target in attributes:
            lines.setdefault(attributes[target], getattr(node, "lineno", 0))
        if isinstance(node, ast.Call) and _call_name(node) in ("Index", "UniqueConstraint"):
            name = _string(node.args[0], {}) if node.args else None
            for keyword in node.keywords:
                if keyword.arg == "name":
                    name = _string(keyword.value, {})
            if name:
                lines.setdefault(name, node.lineno)
    return relative, lines


def _model_violations(existing_tables: set[str]) -> tuple[list[Violation], list[str]]:
    import omnigent.db  # noqa: F401  # Registers every model on the two metadatas.
    from omnigent.db.db_models import ConversationBase, OmnigentBase

    classes: dict[str, type] = {}
    for base in (OmnigentBase, ConversationBase):
        for mapper in base.registry.mappers:
            classes[getattr(mapper.local_table, "name", "")] = mapper.class_
    found: list[Violation] = []
    tables: list[str] = []
    for metadata in (OmnigentBase.metadata, ConversationBase.metadata):
        for table in metadata.sorted_tables:
            tables.append(table.name)
            path, lines = _definition_lines(table, classes.get(table.name))
            for violation in table_violations(table, new_table=table.name not in existing_tables):
                line = lines.get(violation.item) or lines.get("", 0)
                found.append(replace(violation, path=path, line=line))
    return found, tables


def check() -> list[str]:
    """Check the models and the migrations newer than the baseline."""
    baseline = json.loads(BASELINE.read_text())
    found, tables = _model_violations(set(baseline.get("existing_tables", [])))
    output = subprocess.check_output(["git", "ls-files", "-z", MIGRATIONS_DIR.as_posix()])
    paths = [name for name in filter(None, output.decode().split("\0")) if name.endswith(".py")]
    sources = {path: Path(path).read_text() for path in sorted(paths)}
    names = {Path(path).name: path for path in sources}
    existing = set(baseline.get("existing_migrations", []))
    checked = [path for name, path in names.items() if name not in existing]
    found.extend(migration_violations(sources, checked))
    growth, edited = _base_checks(baseline, sources, existing)
    found.extend(edited)
    files = {path: Path(path).read_text() for path in {item.path for item in found if item.path}}
    kept, unexplained = apply_suppressions(found, files)
    return compare_with_baseline(kept, baseline, tables, names) + growth + unexplained


def apply_suppressions(
    found: list[Violation], sources: dict[str, str]
) -> tuple[list[Violation], list[str]]:
    """Drop findings suppressed on their line, and report suppressions with no reason.

    :param found: Findings, each carrying the path and line its suppression goes on.
    :param sources: The source of every path a finding names.
    :returns: The findings that remain, and one message per suppression with no
        ``-- <reason>``.
    """
    from dev.lint._framework import disabled_rules_by_line

    disabled = {path: disabled_rules_by_line(source) for path, source in sources.items()}
    suppressed = [violation for violation in found if _suppressed(violation, disabled)]
    kept = [violation for violation in found if not _suppressed(violation, disabled)]
    return kept, unexplained_suppressions(suppressed, sources)


if __name__ == "__main__":
    messages = check()
    for message in messages:
        print(message)
    sys.exit(1 if messages else 0)
