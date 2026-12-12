"""Check the SQLAlchemy models and new Alembic migrations against the database guide.

``docs/DATABASE_BEST_PRACTICES.md`` is the contract; this rule enforces the parts
of it that can be read from the schema without judging the workload. Each finding
names a sub-rule (``db-*``), the table and column or index, the reason, the fix,
and the guide section.

Model rules run over ``OmnigentBase.metadata`` and ``ConversationBase.metadata``,
with column types compiled for MySQL and PostgreSQL. Migration rules run over the
``upgrade()`` path of every migration not listed in the baseline, and of a listed
migration that the branch edits, reporting only what the edit adds. Migrations are
replayed in revision order; helper calls bind their parameters to the call's
literals. A table or column the lint can't resolve identifies nothing: its drop is
reported, and adding or renaming it authorizes no later drop. A drop is staged only
when an earlier migration renamed that object to a deprecated name (one containing
``deprecated``, such as ``body_deprecated``).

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
import inspect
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
    "entries to it."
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
    r"(PROCEDURE|FUNCTION|TRIGGER|EVENT)\b",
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
        reported again.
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
    revision: str
    down_revisions: tuple[str, ...]


def _parse_migration(name: str, source: str) -> _Migration:
    tree = ast.parse(source)
    revision = ""
    down: tuple[str, ...] = ()
    for node in tree.body:
        targets: Sequence[ast.expr] = ()
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            try:
                literal = ast.literal_eval(value) if value is not None else None
            except ValueError:
                continue
            if target.id == "revision" and isinstance(literal, str):
                revision = literal
            elif target.id == "down_revision":
                if isinstance(literal, str):
                    down = (literal,)
                elif isinstance(literal, list | tuple):
                    down = tuple(str(item) for item in literal)
    return _Migration(name, tree, revision, down)


def _module_strings(tree: ast.Module) -> dict[str, str | None]:
    """Module-level names in assignment order, to resolve table and SQL constants.

    A name bound to a string (a literal, a ``+`` of constants, an f-string of them)
    maps to it; a name any other module-level statement binds maps to None, so a
    later non-literal assignment shadows an earlier literal one.
    """
    strings: dict[str, str | None] = {}
    for node in tree.body:
        targets: Sequence[ast.expr] = ()
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        for target in targets:
            for item in ast.walk(target):
                if isinstance(item, ast.Name):
                    single = item is target and isinstance(node, ast.Assign | ast.AnnAssign)
                    single = single and len(targets) == 1
                    strings[item.id] = _string(value, strings) if single else None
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
    """

    name: str
    call: ast.Call
    table: str
    batch: bool
    line: int
    names: Mapping[str, str | None] = field(default_factory=dict)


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
    found: list[_Op] = []

    def run(
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        stack: tuple[str, ...],
        names: Mapping[str, str | None],
        visible: Mapping[str, Any],
    ) -> None:
        scope: dict[str, Any] = dict(visible)
        batches: dict[str, str] = {}
        body(function.body, scope, batches, stack, dict(names))

    def body(
        statements: list[ast.stmt],
        scope: dict[str, Any],
        batches: dict[str, str],
        stack: tuple[str, ...],
        names: dict[str, str | None],
    ) -> None:
        for statement in statements:
            visit(statement, statement, scope, batches, stack, names)

    def visit(
        node: ast.AST,
        statement: ast.stmt,
        scope: dict[str, Any],
        batches: dict[str, str],
        stack: tuple[str, ...],
        names: dict[str, str | None],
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
                visit(item.context_expr, node, scope, batches, stack, names)
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and _call_name(call) == "batch_alter_table"
                    and isinstance(item.optional_vars, ast.Name)
                ):
                    table = _string(_argument(call, 0, "table_name"), names)
                    batches[item.optional_vars.id] = table or _UNRESOLVED
            body(node.body, scope, batches, stack, names)
            return
        if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
            for target in ast.walk(node.target):
                if isinstance(target, ast.Name):
                    names[target.id] = None  # A loop variable has no single value.
        for child in ast.iter_child_nodes(node):
            visit(
                child,
                child if isinstance(child, ast.stmt) else statement,
                scope,
                batches,
                stack,
                names,
            )
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            # A local name that holds a literal (`tmp = f"{column}_int"`) resolves;
            # any other assignment shadows what the name meant before.
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            plain = isinstance(node, ast.Assign | ast.AnnAssign) and len(targets) == 1
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name):
                        names[item.id] = (
                            _string(node.value, names) if plain and item is target else None
                        )
            return
        if not isinstance(node, ast.Call):
            return
        name = _call_name(node)
        if name is None:
            return
        if isinstance(node.func, ast.Name) and name not in scope:
            name = aliases.get(name, name)
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
        receiver_name = receiver.id if isinstance(receiver, ast.Name) else ""
        if receiver_name in batches:
            found.append(
                _Op(name, node, batches[receiver_name], True, statement.lineno, dict(names))
            )
        else:
            position, keyword = _TABLE_ARGUMENT.get(name, (0, "table_name"))
            table = _string(_argument(node, position, keyword), names) or _UNRESOLVED
            found.append(_Op(name, node, table, False, statement.lineno, dict(names)))
        if isinstance(node.func, ast.Name) and name not in stack and name != "downgrade":
            definition = scope.get(name)
            if definition is not None:
                callee, environment, visible = definition
                run(callee, (*stack, name), _bind(callee, node, names, environment), visible)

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


def _sorted_migrations(migrations: list[_Migration]) -> list[_Migration]:
    """Migrations in revision order: each after every revision it revises."""
    by_revision = {migration.revision: migration for migration in migrations}
    ordered: list[_Migration] = []
    seen: set[str] = set()

    def visit(migration: _Migration) -> None:
        if migration.revision in seen:
            return
        seen.add(migration.revision)
        for parent in migration.down_revisions:
            if parent in by_revision:
                visit(by_revision[parent])
        ordered.append(migration)

    for migration in sorted(migrations, key=lambda item: item.name):
        visit(migration)
    return ordered


def _deprecated(name: str) -> bool:
    """Whether a rename target marks the object as deprecated, such as ``body_deprecated``."""
    return "deprecated" in name.lower()


@dataclass(frozen=True)
class _Lifetime:
    """When the table or column now under a name came to have it.

    :param created_in: The migration that created it, ``""`` if before the history.
    :param renamed_in: The migration that renamed it to this deprecated name, if any.
        A rename to an ordinary name (``owner`` to ``user_id``) retires nothing.
    """

    created_in: str = ""
    renamed_in: str = ""

    def retired_before(self, migration: str) -> bool:
        """Whether an earlier migration renamed it, so dropping it now is staged."""
        return bool(self.renamed_in) and self.renamed_in != migration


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


def _resolved(*names: str) -> bool:
    return _UNRESOLVED not in names


def _swap_targets(operations: list[_Op]) -> set[tuple[str, str]]:
    """Columns that a copy added in this migration is renamed to: a type-change swap.

    ``add_column(tmp)``, copy, ``drop_column(col)``, then ``alter_column(tmp,
    new_column_name=col)`` keeps ``col``'s data, so that drop is not a destructive one.
    A rename of a column the migration did not add does not make a drop safe, and
    neither does an add or a rename whose names are unresolved.
    """
    added: set[tuple[str, str]] = set()
    targets: set[tuple[str, str]] = set()
    for op in operations:
        if op.name == "add_column":
            column = _added_column(op)
            if column is not None and _resolved(op.table, column):
                added.add((op.table, column))
        elif op.name == "alter_column":
            renamed = _renamed_column(op)
            if (
                renamed is not None
                and _resolved(op.table, *renamed)
                and (op.table, renamed[0]) in added
            ):
                targets.add((op.table, renamed[1]))
    return targets


def _sql_text(node: ast.AST | None, strings: Mapping[str, str | None]) -> str | None:
    """The SQL text a call runs: a string, a ``text("...")`` call, or an f-string."""
    if isinstance(node, ast.Call) and _call_name(node) == "text" and node.args:
        node = node.args[0]
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue) and value.format_spec is None:
                # A resolvable name splices its value; anything else is unknown text.
                resolved = _string(value.value, strings) if value.conversion == -1 else None
                parts.append(resolved if resolved is not None else " ? ")
            else:
                parts.append(" ? ")
        return "".join(parts)
    return _string(node, strings)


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


def migration_violations(sources: dict[str, str], checked: Iterable[str]) -> list[Violation]:
    """Change-safety findings in the ``upgrade()`` path of the ``checked`` migrations.

    Every migration is replayed in revision order and each ``upgrade()`` in source
    order, tracking when each table and column got its current name. A drop is
    staged only if that object was renamed by an earlier migration, or lived only
    within this one; creating or renaming another object under the name later does
    not count.

    :param sources: Every migration's source, by path. All of them are history for
        the checked ones.
    :param checked: Paths of the migrations to report on.
    """
    migrations = _sorted_migrations(
        [_parse_migration(name, source) for name, source in sources.items()]
    )
    checked = set(checked)
    tables: dict[str, _Lifetime] = {}
    columns: dict[tuple[str, str], _Lifetime] = {}
    index_columns: dict[str, tuple[str, ...]] = {}
    found: list[Violation] = []
    for migration in migrations:
        found.extend(_replay(migration, migration.name in checked, tables, columns, index_columns))
    return found


def _replay(
    migration: _Migration,
    report: bool,
    tables: dict[str, _Lifetime],
    columns: dict[tuple[str, str], _Lifetime],
    index_columns: dict[str, tuple[str, ...]],
) -> Iterator[Violation]:
    """Apply one migration's operations to the history, yielding findings if ``report``.

    An operation whose table or column is unresolved records nothing: it does not
    create, rename or authorize dropping any object, and a drop of it is reported.
    """
    operations = _operations(migration)
    swaps = _swap_targets(operations)
    dropped_indexes: set[str] = set()
    primary_key_tables: set[str] = set()
    here = migration.name

    def violation(rule: str, op: _Op, table: str, item: str, message: str) -> Violation:
        return Violation(rule, table, item, message, migration.name, op.line)

    def created_here(table: str) -> bool:
        return tables.get(table, _Lifetime()).created_in == here

    def move_columns(old: str, new: str | None) -> None:
        for key in [key for key in columns if key[0] == old]:
            lifetime = columns.pop(key)
            if new is not None:
                columns[(new, key[1])] = lifetime

    for op in operations:
        table = op.table
        if op.name == "create_table":
            if not _resolved(table):
                continue
            move_columns(table, None)
            tables[table] = _Lifetime(created_in=here)
            for argument in op.call.args[1:]:
                if isinstance(argument, ast.Call) and (name := _column_name(argument, op.names)):
                    columns[(table, name)] = _Lifetime(created_in=here)
        elif op.name == "rename_table":
            new = _string(_argument(op.call, 1, "new_table_name"), op.names) or _UNRESOLVED
            lifetime = tables.pop(table, _Lifetime()) if _resolved(table) else None
            if not _resolved(new):
                move_columns(table, None)
                continue
            # From an unresolved table, whatever now has the new name is unknown.
            tables[new] = (
                replace(lifetime, renamed_in=here if _deprecated(new) else "")
                if lifetime is not None
                else _Lifetime()
            )
            move_columns(new, None)
            if lifetime is not None:
                move_columns(table, new)
        elif op.name == "drop_table" and not op.batch:
            lifetime = tables.pop(table, _Lifetime())
            move_columns(table, None)
            staged = _resolved(table) and (
                lifetime.created_in == here or lifetime.retired_before(here)
            )
            if report and not staged:
                yield violation(
                    "db-rename-before-drop",
                    op,
                    table,
                    "",
                    "drops a table that no earlier migration renamed to a deprecated name. "
                    "Rename it first (to a name containing `deprecated`, such as "
                    "`<name>_deprecated`), observe the deployment, then drop it in a later "
                    f"migration ({GUIDE} > Deployment practices).",
                )
        elif op.name == "add_column":
            column = _added_column(op)
            if column is not None and _resolved(table, column):
                columns[(table, column)] = _Lifetime(created_in=here)
        elif op.name == "alter_column":
            renamed = _renamed_column(op)
            if renamed is not None:
                old, new = renamed
                lifetime = (
                    columns.pop((table, old), _Lifetime()) if _resolved(table, old) else None
                )
                if _resolved(table, new):
                    # From an unresolved column, whatever now has the new name is unknown.
                    columns[(table, new)] = (
                        replace(lifetime, renamed_in=here if _deprecated(new) else "")
                        if lifetime is not None
                        else _Lifetime()
                    )
        elif op.name == "drop_column":
            name = _dropped_column(op)
            lifetime = columns.pop((table, name), _Lifetime())
            staged = _resolved(table, name) and (
                created_here(table)
                or lifetime.created_in == here
                or lifetime.retired_before(here)
                or (table, name) in swaps
            )
            if report and not staged:
                yield violation(
                    "db-rename-before-drop",
                    op,
                    table,
                    name,
                    "drops a column that no earlier migration renamed to a deprecated name. "
                    "Rename it first (to a name containing `deprecated`, such as "
                    "`<name>_deprecated`), observe the deployment, then drop it in a later "
                    f"migration ({GUIDE} > Deployment practices).",
                )
        elif op.name == "drop_index":
            name = _string(_argument(op.call, 0, "index_name"), op.names)
            if name:
                dropped_indexes.add(name)
        elif op.name == "create_index":
            name = _string(_argument(op.call, 0, "index_name"), op.names)
            new_columns = _string_list(
                _argument(op.call, 1 if op.batch else 2, "columns"), op.names
            )
            before = index_columns.get(name or "")
            if (
                report
                and name in dropped_indexes
                and before is not None
                and new_columns is not None
                and new_columns[: len(before)] != before
            ):
                yield violation(
                    "db-index-changed-in-place",
                    op,
                    table,
                    name or "",
                    f"recreates the index with columns ({', '.join(new_columns)}) instead of "
                    f"({', '.join(before)}). Add a new index under a new name and retire the "
                    f"old one through the staged process ({GUIDE} > Deployment practices).",
                )
            if name and new_columns is not None:
                index_columns[name] = new_columns
        elif report and _changes_primary_key(op) and not created_here(table):
            if table in primary_key_tables:
                continue  # One finding per table: the drop and the create are one change.
            primary_key_tables.add(table)
            yield violation(
                "db-primary-key-change",
                op,
                table,
                "",
                "changes an existing table's primary key. Lookups by the old key lose their "
                "index; keep a secondary index that leads with the old key columns and "
                f"explain the rollout in the PR ({GUIDE} > Primary keys).",
            )
        elif report and op.name == "create_foreign_key":
            yield violation(
                "db-no-foreign-keys",
                op,
                table,
                "",
                "adds a foreign key. Keep the relationship in bounded application operations "
                f"({GUIDE} > Types and constraints).",
            )
        elif report and op.name in ("ForeignKey", "ForeignKeyConstraint"):
            yield violation(
                "db-no-foreign-keys",
                op,
                "?",
                "",
                "declares a foreign key. Keep the relationship in bounded application "
                f"operations ({GUIDE} > Types and constraints).",
            )
        elif op.name in _SQL_CALLS:
            sql = _sql_text(_argument(op.call, 0, "statement"), op.names)
            # Raw `DROP TABLE` / `ALTER TABLE ... DROP COLUMN` follow the same staging.
            for dropped_table, dropped_column in _sql_drops(sql or ""):
                if dropped_column:
                    lifetime = columns.pop((dropped_table, dropped_column), _Lifetime())
                    staged = _resolved(dropped_table, dropped_column) and (
                        created_here(dropped_table)
                        or lifetime.created_in == here
                        or lifetime.retired_before(here)
                    )
                else:
                    lifetime = tables.pop(dropped_table, _Lifetime())
                    move_columns(dropped_table, None)
                    staged = _resolved(dropped_table) and (
                        lifetime.created_in == here or lifetime.retired_before(here)
                    )
                if report and not staged:
                    kind = "column" if dropped_column else "table"
                    yield violation(
                        "db-rename-before-drop",
                        op,
                        dropped_table,
                        dropped_column,
                        f"drops a {kind} in raw SQL that no earlier migration renamed to a "
                        "deprecated name. Rename it first (to a name containing `deprecated`), "
                        "observe the deployment, then drop it in a later migration "
                        f"({GUIDE} > Deployment practices).",
                    )
            match = _STORED_ROUTINE.search(_SQL_NOISE.sub(" ", sql)) if report and sql else None
            if match:
                yield violation(
                    "db-no-stored-procedures",
                    op,
                    "?",
                    "",
                    f"creates a stored {match.group(1).lower()}. Keep the logic in the "
                    f"application data-access layer ({GUIDE} > Stored procedures).",
                )


def _changes_primary_key(op: _Op) -> bool:
    if op.name == "create_primary_key":
        return True
    return op.name == "drop_constraint" and any(
        item.arg == "type_"
        and isinstance(item.value, ast.Constant)
        and item.value.value == "primary"
        for item in op.call.keywords
    )


def _string_list(
    node: ast.AST | None, strings: Mapping[str, str | None]
) -> tuple[str, ...] | None:
    if not isinstance(node, ast.List | ast.Tuple):
        return None
    values = [_string(element, strings) for element in node.elts]
    if any(value is None for value in values):
        return None
    return tuple(value for value in values if value is not None)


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

    The migration is checked twice with the rest of history unchanged: as edited and
    as it was at the merge base. Only findings beyond the base version's are new, so
    an edit near old drops doesn't report them again. A migration absent at the merge
    base is new, and all of its findings count.
    """
    found = migration_violations(sources, [path])
    if base_source is None:
        return found
    before = Counter(
        (item.rule, item.table, item.item)
        for item in migration_violations({**sources, path: base_source}, [path])
    )
    added = []
    for item in found:
        key = (item.rule, item.table, item.item)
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
