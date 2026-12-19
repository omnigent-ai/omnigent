"""The shared data-query classifier: built-in SQL CLI patterns and spec rules."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from omnigent.data_queries import DataQuery, classify_tool_call, split_mcp_tool_name
from omnigent.spec.data_queries import parse_data_queries
from omnigent.spec.types import DataQueriesSpec


def _shell(
    command: str | list[str], result: str | None = None, **kwargs: object
) -> DataQuery | None:
    return classify_tool_call("Bash", {"command": command}, result, **kwargs)  # type: ignore[arg-type]


def _spec(*rules: dict[str, object], builtins: bool = True) -> DataQueriesSpec:
    spec = parse_data_queries({"builtins": builtins, "rules": list(rules)})
    assert spec is not None
    return spec


@pytest.mark.parametrize(
    ("command", "rule", "sql", "source"),
    [
        # psql
        ("psql -d analytics -c 'SELECT 1'", "psql", "SELECT 1", "analytics"),
        (
            "psql --dbname=analytics --command=\"SELECT count(*) FROM t WHERE name = 'a b'\"",
            "psql",
            "SELECT count(*) FROM t WHERE name = 'a b'",
            "analytics",
        ),
        (
            "PGPASSWORD=s3cret /opt/homebrew/bin/psql 'postgresql://me:s3cret@db/prod' "
            "-c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "postgresql://me:***@db/prod",
        ),
        (
            "psql 'host=db password=s3cret dbname=shop' -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "host=db password=*** dbname=shop",
        ),
        (
            "psql 'postgres://me:p@ss/w0rd@db/prod' -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "postgres://me:***@db/prod",
        ),
        ("psql 'host=db passwd = s3cret' -c 'SELECT 1'", "psql", "SELECT 1", "host=db passwd=***"),
        (
            "psql \"host=db password='s3\\'cr et' dbname=shop\" -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "host=db password=*** dbname=shop",
        ),
        (
            "psql \"host=db password=s3\\ cr\\\\et dbname=shop\" -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "host=db password=*** dbname=shop",
        ),
        (
            "psql 'host=db sslpassword=k3y dbname=shop' -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "host=db sslpassword=*** dbname=shop",
        ),
        (
            "psql 'postgres://me@db/prod?sslpassword=k3y' -c 'SELECT 1'",
            "psql",
            "SELECT 1",
            "postgres://me@db/prod?sslpassword=***",
        ),
        ("env -i PATH=/bin psql -h db -U me shop -c 'select 1'", "psql", "select 1", "shop"),
        ("psql -tAc 'select 1' shop", "psql", "select 1", "shop"),
        ("psql -c 'select 1' 2>&1", "psql", "select 1", None),
        ("psql -c 'select 1' > out.txt shop", "psql", "select 1", "shop"),
        ("psql -c 'select 1' 2>/dev/null shop", "psql", "select 1", "shop"),
        ('psql -d db -c "it\'s" \\\n  -X', "psql", "it's", "db"),
        ("psql -c 'select 1' -c 'select 2;'", "psql", "select 1;\nselect 2;", None),
        pytest.param(
            "psql -d first --dbname=second -c 'select 1' -c 'select 2'",
            "psql",
            "select 1;\nselect 2;",
            "second",
            id="repeated-source-flag-last-wins",
        ),
        ("sudo -u postgres psql -c \"SELECT 'it''s'\"", "psql", "SELECT 'it''s'", None),
        ('psql -c \'SELECT "Name" FROM "T"\'', "psql", 'SELECT "Name" FROM "T"', None),
        ('psql -c "SELECT \\"Name\\" FROM t"', "psql", 'SELECT "Name" FROM t', None),
        ("psql -c 'SELECT 1; SELECT 2' -- shop", "psql", "SELECT 1; SELECT 2", "shop"),
        ("bash -lc \"psql -c 'select 1'\"", "psql", "select 1", None),
        ("cd /tmp && psql -c 'select 1' | head -5", "psql", "select 1", None),
        ("timeout 30 psql -c 'select 1'", "psql", "select 1", None),
        ("psql -h db \\\n  -d shop \\\n  -c 'select 1'", "psql", "select 1", "shop"),
        ("psql -c 'select a\nfrom t'", "psql", "select a\nfrom t", None),
        # bq query
        ("bq query --use_legacy_sql=false 'SELECT 1'", "bq-query", "SELECT 1", None),
        (
            'bq --project_id my-proj --location=US query --format=json "SELECT * FROM ds.t"',
            "bq-query",
            "SELECT * FROM ds.t",
            "my-proj",
        ),
        ("bq query --dataset_id=ds --nouse_legacy_sql 'SELECT 1'", "bq-query", "SELECT 1", "ds"),
        # duckdb
        ('duckdb warehouse.duckdb -c "SELECT 42"', "duckdb", "SELECT 42", "warehouse.duckdb"),
        ("duckdb -csv -c 'select 1'", "duckdb", "select 1", None),
        ("duckdb -c 'select 1' > out.txt", "duckdb", "select 1", None),
        # sqlite3
        (
            "sqlite3 -header app.db 'SELECT * FROM users;'",
            "sqlite3",
            "SELECT * FROM users;",
            "app.db",
        ),
        ("sqlite3 -cmd '.mode csv' app.db \"select 1\"", "sqlite3", "select 1", "app.db"),
        ("sqlite3 app.db 'select 1' > dump.txt", "sqlite3", "select 1", "app.db"),
        # mysql / mariadb
        ("mysql -h db -u root -pSecret shop -e 'SELECT 1'", "mysql", "SELECT 1", "shop"),
        ("mysql --database=shop --execute='select 1'", "mysql", "select 1", "shop"),
        ("mariadb -D shop -e 'select 1'", "mariadb", "select 1", "shop"),
        # snowsql
        ("snowsql -c prod -q 'select 1'", "snowsql", "select 1", "prod"),
        ('snowsql -d ANALYTICS -w WH -q "select 1"', "snowsql", "select 1", "ANALYTICS"),
        # clickhouse
        (
            'clickhouse client --query "SELECT 1" --database logs',
            "clickhouse-client",
            "SELECT 1",
            "logs",
        ),
        ("clickhouse-client -q 'select 1'", "clickhouse-client", "select 1", None),
        # trino / presto
        (
            "trino --server https://t:8443 --catalog hive --execute 'SELECT 1'",
            "trino",
            "SELECT 1",
            "hive",
        ),
        (
            "presto --server http://p:8080 --execute 'SELECT 1'",
            "presto",
            "SELECT 1",
            "http://p:8080",
        ),
    ],
)
def test_builtin_cli_patterns(command: str, rule: str, sql: str, source: str | None) -> None:
    """Each built-in CLI reads its SQL and source through quoting, wrappers and paths."""
    assert _shell(command) == DataQuery(
        kind="query",
        matcher="shell",
        sql=sql,
        source=source,
        row_count=None,
        rule=rule,
        origin="builtin",
    )


@pytest.mark.parametrize(
    "command",
    [
        "psql --help",
        "psql -d shop",
        "psql -d shop -c",
        "bq query --help 'SELECT 1'",
        "bq ls my_dataset",
        "bq query",
        "duckdb --version",
        "duckdb app.db",
        "sqlite3 app.db",
        "trino --execute 'SELECT 1' --help",
        "mysql -e",
        "snowsql -q '   '",
        "echo psql -c 'SELECT 1'",
        'grep -r "psql -c" .',
        "cat q.sql | psql shop",
        'psql -c "$(cat q.sql)"',
        "xpsql -c 'SELECT 1'",
        "clickhouse server --query 'x'",
        "psql -c 'unterminated",
        "sqlite3 my.db < schema.sql",
        "sqlite3 my.db > dump.txt",
        "bq query < q.sql",
        "mysql -pSecrete shop",
    ],
)
def test_commands_that_run_no_query_are_not_classified(command: str) -> None:
    """Help, version, interactive sessions and look-alikes aren't queries."""
    assert _shell(command) is None


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("Bash", {"command": "psql -c 'select 1'"}),
        ("sys_os_shell", {"command": "psql -c 'select 1'"}),
        ("mcp__omnigent__sys_os_shell", {"command": "psql -c 'select 1'"}),
        ("bash", {"command": "psql -c 'select 1'"}),
        ("exec_command", {"cmd": "psql -c 'select 1'"}),
        ("shell", {"command": ["bash", "-lc", "psql -c 'select 1'"]}),
        ("shell", {"command": ["psql", "-c", "select 1"]}),
    ],
)
def test_every_harness_shell_tool_is_read(name: str, arguments: dict[str, object]) -> None:
    """Harness shell tools, string commands and argv lists all classify the same."""
    query = classify_tool_call(name, arguments)
    assert query is not None and (query.rule, query.sql) == ("psql", "select 1")


def test_only_shell_tools_are_read_as_commands() -> None:
    """A non-shell tool whose argument looks like a command isn't a query."""
    assert classify_tool_call("Write", {"command": "psql -c 'select 1'"}) is None
    assert classify_tool_call("linear__shell", {"command": "psql -c 'select 1'"}) is None


def test_recorded_json_arguments_are_parsed() -> None:
    """Items store arguments as a JSON string; it reads like the mapping."""
    recorded = json.dumps({"command": "duckdb -c 'select 1'"})
    query = classify_tool_call("Bash", recorded)
    assert query is not None and query.sql == "select 1"
    assert classify_tool_call("Bash", "{not json") is None


@pytest.mark.parametrize(
    ("command", "result", "rows"),
    [
        ("psql -c 'select 1'", " ?column?\n----------\n        1\n(1 row)\n", 1),
        ("psql -c 'select 1'", json.dumps({"stdout": "a\n---\n(12 rows)\n", "exit_code": 0}), 12),
        ("psql -c 'select 1'", "no footer here", None),
        pytest.param("psql -c 'select 1'", f"({'9' * 5000} rows)\n", None, id="oversized-footer"),
        ("mysql -e 'select 1' -t", "+---+\n| 1 |\n+---+\n3 rows in set (0.00 sec)\n", 3),
        (
            "bq query --format=json 'select 1'",
            json.dumps({"stdout": json.dumps([{"a": 1}, {"a": 2}]), "exit_code": 0}),
            2,
        ),
        ("duckdb -json -c 'select 1'", json.dumps([{"x": 1}]), 1),
        ("duckdb -json -c 'select 1'", "[1, 2, 3]", None),
        pytest.param(
            "duckdb -json -c 'select 1'",
            json.dumps([{"type": "text", "text": "a"}, {"type": {"name": "x"}, "text": "b"}]),
            2,
            id="rows-with-object-type-column",
        ),
        ("sqlite3 -json app.db 'select 1'", "[]", 0),
        pytest.param("sqlite3 app.db 'select count(*) from t'", "12\n", None, id="scalar-value"),
        pytest.param(
            "duckdb -c 'select count(*) from t'",
            json.dumps({"stdout": "12\n", "exit_code": 0}),
            None,
            id="scalar-value-in-envelope",
        ),
        pytest.param(
            "sqlite3 app.db 'select count(*) from t'",
            json.dumps([{"type": "text", "text": "12"}]),
            None,
            id="scalar-value-in-text-block",
        ),
    ],
)
def test_builtin_row_counts(command: str, result: str, rows: int | None) -> None:
    """Row counts come from psql/mysql footers or a JSON array of records."""
    query = _shell(command, result)
    assert query is not None and query.row_count == rows


def test_spec_rules_take_precedence_over_builtins() -> None:
    """A spec rule for a built-in CLI wins; one that finds no SQL falls through."""
    spec = _spec(
        {
            "name": "team_psql",
            "shell": "psql",
            "sql": {"flag": ["-c"]},
            "source": {"value": "team warehouse"},
        },
        {"name": "never", "shell": "duckdb", "sql": {"flag": "--sql"}},
    )
    psql = _shell("psql -d shop -c 'select 1'", spec=spec)
    assert psql is not None
    assert (psql.rule, psql.origin, psql.source) == ("team_psql", "spec", "team warehouse")
    duckdb = _shell("duckdb -c 'select 1'", spec=spec)
    assert duckdb is not None and (duckdb.rule, duckdb.origin) == ("duckdb", "builtin")


def test_rules_match_in_declaration_order_across_matchers() -> None:
    """An earlier shell rule beats a later tool-name rule for the same shell call."""
    spec = _spec(
        {"name": "team_psql", "shell": "psql", "sql": {"flag": "-c"}},
        {"name": "any_bash", "mcp": {"tool": "Bash"}, "source": {"value": "laptop"}},
    )
    query = _shell("psql -c 'select 1'", spec=spec)
    assert query is not None and (query.rule, query.kind) == ("team_psql", "query")
    reversed_spec = _spec(
        {"name": "any_bash", "mcp": {"tool": "Bash"}, "source": {"value": "laptop"}},
        {"name": "team_psql", "shell": "psql", "sql": {"flag": "-c"}},
    )
    query = _shell("psql -c 'select 1'", spec=reversed_spec)
    assert query is not None and (query.rule, query.kind) == ("any_bash", "source")


def test_a_chained_command_reports_the_first_matching_rule() -> None:
    """Rules keep their order across a chain; each rule reads the chain's commands in order."""
    spec = _spec(
        {"name": "first", "shell": "psql", "sql": {"flag": "-c"}},
        {"name": "second", "shell": "duckdb", "sql": {"flag": "-c"}},
        builtins=False,
    )
    query = _shell("duckdb -c 'select 2' && psql -c 'select 1'", spec=spec)
    assert query is not None and (query.rule, query.sql) == ("first", "select 1")
    query = _shell("psql -c 'select 1' && psql -c 'select 2'", spec=spec)
    assert query is not None and query.sql == "select 1"


def test_spec_can_turn_the_builtins_off() -> None:
    """``builtins: false`` drops every built-in pattern but keeps the spec's own rules."""
    spec = _spec(
        {"name": "mycli", "shell": "mycli query", "sql": {"positional": 0}}, builtins=False
    )
    assert _shell("psql -c 'select 1'", spec=spec) is None
    query = _shell("mycli --profile=prod query 'select 1'", spec=spec)
    assert query is not None and (query.rule, query.sql) == ("mycli", "select 1")


def test_spec_shell_rule_reads_a_scalar_whole_result_as_its_count() -> None:
    """A spec's explicit ``result: ""`` takes a plain-number stdout; the built-in doesn't."""
    spec = _spec(
        {
            "name": "counts",
            "shell": "sqlite3",
            "sql": {"positional": 1},
            "row_count": {"result": ""},
        }
    )
    command = "sqlite3 app.db 'select count(*) from t'"
    declared = _shell(command, "12\n", spec=spec)
    assert declared is not None and (declared.rule, declared.row_count) == ("counts", 12)
    builtin = _shell(command, "12\n")
    assert builtin is not None and (builtin.rule, builtin.row_count) == ("sqlite3", None)


def test_spec_shell_rule_with_subcommand_and_value_flags() -> None:
    """Flags between prefix words are skipped; declared value flags don't shift positionals."""
    spec = _spec(
        {
            "name": "warehouse_cli",
            "shell": ["wh", "sql", "run"],
            "value_flags": ["--profile"],
            "sql": {"positional": 0},
            "source": [{"flag": "--db"}, {"value": "default"}],
            "row_count": {"result": "rows"},
        },
    )
    query = _shell(
        "wh --profile prod sql run --db=sales 'select 1'",
        json.dumps({"stdout": json.dumps({"rows": [[1], [2]]}), "exit_code": 0}),
        spec=spec,
    )
    assert query == DataQuery(
        kind="query",
        matcher="shell",
        sql="select 1",
        source="sales",
        row_count=2,
        rule="warehouse_cli",
        origin="spec",
    )
    fallback = _shell("wh sql run 'select 1'", spec=spec)
    assert fallback is not None and fallback.source == "default"
    assert _shell("wh sql list", spec=spec) is None


_WAREHOUSE_RULE: dict[str, object] = {
    "name": "warehouse_sql",
    "mcp": {"server": "warehouse", "tool": "execute_sql"},
    "sql": {"argument": "statement"},
    "source": [{"arguments": ["catalog", "schema"]}, {"argument": "warehouse_id"}],
    "row_count": {"result": "manifest.total_row_count"},
}


@pytest.mark.parametrize(
    "name",
    [
        "mcp__warehouse__execute_sql",
        "warehouse__execute_sql",
        "mcp__omnigent__warehouse__execute_sql",
    ],
)
def test_mcp_rule_reads_arguments_and_result(name: str) -> None:
    """An MCP rule reads SQL and source from arguments and rows from a content-block result."""
    result = json.dumps(
        [{"type": "text", "text": json.dumps({"manifest": {"total_row_count": "12"}})}]
    )
    query = classify_tool_call(
        name,
        {"statement": "SELECT * FROM orders", "catalog": "main", "schema": "sales"},
        result,
        spec=_spec(_WAREHOUSE_RULE),
    )
    assert query == DataQuery(
        kind="query",
        matcher="mcp",
        sql="SELECT * FROM orders",
        source="main.sales",
        row_count=12,
        rule="warehouse_sql",
        origin="spec",
    )


def test_mcp_rule_needs_its_sql_and_its_server() -> None:
    """Another server's tool, or a call without the SQL argument, doesn't match."""
    spec = _spec(_WAREHOUSE_RULE)
    assert classify_tool_call("other__execute_sql", {"statement": "SELECT 1"}, spec=spec) is None
    assert classify_tool_call("warehouse__execute_sql", {"query": "SELECT 1"}, spec=spec) is None
    fallback = classify_tool_call(
        "warehouse__execute_sql", {"statement": "SELECT 1", "warehouse_id": 42}, spec=spec
    )
    assert fallback is not None and fallback.source == "42"


def test_claude_sdk_host_config_mcp_tool_matches_only_a_rule_without_server() -> None:
    """claude-sdk stores a Claude-owned server's tool bare; a rule naming the server misses it."""
    tool_only_rule = {**_WAREHOUSE_RULE, "mcp": {"tool": "execute_sql"}}
    arguments = {"statement": "SELECT 1", "warehouse_id": 42}
    matched = classify_tool_call("execute_sql", arguments, spec=_spec(tool_only_rule))
    assert matched is not None
    assert (matched.matcher, matched.sql, matched.source) == ("mcp", "SELECT 1", "42")
    assert classify_tool_call("execute_sql", arguments, spec=_spec(_WAREHOUSE_RULE)) is None


def test_source_only_rules_mark_data_source_reads() -> None:
    """A rule with only a source locator marks every matching call as a source read."""
    spec = _spec(
        {"name": "catalog", "mcp": {"server": "catalog"}, "source": {"argument": "table"}},
        {"name": "bare_tool", "mcp": {"tool": "list_tables"}, "source": {"value": "lake"}},
    )
    described = classify_tool_call("catalog__describe", {"table": "main.sales.orders"}, spec=spec)
    assert described is not None
    assert (described.kind, described.sql, described.source) == (
        "source",
        None,
        "main.sales.orders",
    )
    listed = classify_tool_call("list_tables", {}, spec=spec)
    assert listed is not None and (listed.kind, listed.source) == ("source", "lake")
    unnamed = classify_tool_call("catalog__list", {}, spec=spec)
    assert unnamed is not None and (unnamed.kind, unnamed.source) == ("source", None)


@pytest.mark.parametrize(
    ("locator", "result", "rows"),
    [
        ("rows", json.dumps({"rows": [{"a": 1}, {"a": 2}, {"a": 3}]}), 3),
        ("rows", json.dumps({"rows": 7}), 7),
        ("rows", json.dumps({"rows": True}), None),
        ("rows", json.dumps({"rows": -1}), None),
        ("rows", json.dumps({"rows": 2**63 - 1}), 2**63 - 1),
        ("rows", json.dumps({"rows": 2**63}), None),
        ("rows", json.dumps({"structuredContent": {"rows": 4}, "content": []}), 4),
        ("rows", "not json", None),
        ("rows", None, None),
        pytest.param("", "12", 12, id="root-number"),
        pytest.param("", json.dumps("12"), 12, id="root-json-string"),
        pytest.param(
            "", json.dumps({"content": [{"type": "text", "text": "12"}]}), 12, id="root-text-block"
        ),
        pytest.param("", json.dumps({"stdout": "12\n", "exit_code": 0}), 12, id="root-stdout"),
        pytest.param(
            "",
            json.dumps({"content": [{"type": "text", "text": "12"}], "isError": True}),
            None,
            id="root-error",
        ),
        pytest.param("", "12 rows", None, id="root-message"),
        pytest.param(
            "",
            json.dumps({"content": [{"type": "text", "text": n} for n in ("12", "34")]}),
            2,
            id="blocks-are-rows-not-a-scalar",
        ),
        pytest.param("", "-3", None, id="root-negative"),
    ],
)
def test_result_row_count_shapes(locator: str, result: str | None, rows: int | None) -> None:
    """Row counts accept integers, digit strings and row lists, and nothing else."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "row_count": {"result": locator},
        }
    )
    query = classify_tool_call("run_sql", {"q": "SELECT 1"}, result, spec=spec)
    assert query is not None and query.row_count == rows


_TWO_ROWS_BLOCK = [{"type": "text", "text": json.dumps([{"a": 1}, {"a": 2}])}]
_IMAGE_BLOCK = {"type": "image", "data": "", "mimeType": "image/png"}


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(json.dumps(_TWO_ROWS_BLOCK), id="content-blocks"),
        pytest.param(json.dumps({"content": _TWO_ROWS_BLOCK}), id="content-envelope"),
        pytest.param(
            json.dumps({"content": [*_TWO_ROWS_BLOCK, _IMAGE_BLOCK]}), id="mixed-content"
        ),
        pytest.param(
            json.dumps([{"type": "text", "text": json.dumps({"a": n})} for n in (1, 2)]),
            id="one-block-per-row",
        ),
        pytest.param(
            json.dumps([{"type": "text", "text": "hello"}, {"type": "text", "text": "bye"}]),
            id="rows-with-type-and-text-columns",
        ),
        pytest.param(
            json.dumps([{"type": "text", "text": "hello"}, {"type": {"name": "x"}, "text": "r"}]),
            id="rows-with-object-type-column",
        ),
        pytest.param(
            json.dumps([{"type": "text", "text": "hello"}, {"type": ["x"], "text": "r"}]),
            id="rows-with-array-type-column",
        ),
    ],
)
def test_whole_result_counts_rows_inside_mcp_content_blocks(result: str) -> None:
    """``row_count: {result: ""}`` counts the decoded rows, not the content blocks."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "row_count": {"result": ""},
        }
    )
    query = classify_tool_call("run_sql", {"q": "SELECT 1"}, result, spec=spec)
    assert query is not None and query.row_count == 2


@pytest.mark.parametrize(
    "content",
    [
        pytest.param({"content": [{"type": "text", "text": "ERROR: no relation"}]}, id="error"),
        pytest.param(
            {
                "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                "isError": True,
            },
            id="flagged-error",
        ),
        pytest.param(
            {"content": [{"type": "text", "text": "Query OK, 0 rows affected"}]}, id="message"
        ),
        pytest.param({"content": [{"type": "text", "text": "[1, 2, 3]"}]}, id="scalar-list"),
    ],
)
def test_mcp_messages_are_not_row_counts(content: dict[str, object]) -> None:
    """A text block carrying a message or an error isn't counted as a row."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "row_count": {"result": ""},
        }
    )
    query = classify_tool_call("run_sql", {"q": "SELECT 1"}, json.dumps(content), spec=spec)
    assert query is not None and query.row_count is None


def test_classification_never_runs_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Classifying reads the recorded text only; substitutions in it never execute."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("classification must not run anything")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    monkeypatch.setattr(os, "popen", refuse)
    marker = tmp_path / "ran"
    query = _shell(f"psql -c 'select 1'; echo `touch {marker}`; psql -c \"$(touch {marker})\"")
    assert query is not None and query.sql == "select 1"
    assert not marker.exists()


def test_split_mcp_tool_name() -> None:
    """Server-prefixed names split; Omnigent's own server is transparent."""
    assert split_mcp_tool_name("mcp__linear__get_issue") == ("linear", "get_issue")
    assert split_mcp_tool_name("linear__get_issue") == ("linear", "get_issue")
    assert split_mcp_tool_name("mcp__omnigent__sys_os_shell") == (None, "sys_os_shell")
    assert split_mcp_tool_name("Bash") == (None, "Bash")
    assert split_mcp_tool_name("mcp__omnigent__mcp__omnigent__x") == (None, "x")
    # A recorded name may repeat the prefix far past the recursion limit.
    assert split_mcp_tool_name("mcp__omnigent__" * 2000 + "warehouse__run_sql") == (
        "warehouse",
        "run_sql",
    )
    query = classify_tool_call("omnigent__" * 2000 + "Bash", {"command": "psql -c 'q'"})
    assert query is not None and query.sql == "q"


def test_query_to_dict_is_json_safe() -> None:
    """The client-facing shape carries every field."""
    query = _shell("psql -d shop -c 'select 1'", "(2 rows)")
    assert query is not None
    assert json.loads(json.dumps(query.to_dict())) == {
        "kind": "query",
        "matcher": "shell",
        "sql": "select 1",
        "source": "shop",
        "row_count": 2,
        "rule": "psql",
        "origin": "builtin",
    }


@pytest.mark.parametrize(
    ("arguments", "result"),
    [
        pytest.param("[" * 200_000, None, id="deep-json-arguments"),
        pytest.param({"command": "psql -c 'select 1'"}, '{"a":' * 100_000, id="deep-json-output"),
        pytest.param({"command": "sqlite3 db 'select 1'"}, "[" * 200_000, id="deep-json-rows"),
    ],
)
def test_hostile_recorded_values_dont_raise(arguments: object, result: str | None) -> None:
    """Pathological recorded JSON classifies or doesn't; it never raises."""
    classify_tool_call("Bash", arguments, result)  # type: ignore[arg-type]


def test_oversized_count_strings_are_unknown_counts() -> None:
    """A count past the int-conversion limit is no count, not an exception."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "row_count": {"result": "n"},
        }
    )
    result = json.dumps({"n": "9" * 5000})
    query = classify_tool_call("run_sql", {"q": "SELECT 1"}, result, spec=spec)
    assert query is not None and query.row_count is None


def test_source_redaction_is_linear_in_hostile_input() -> None:
    """Repeated ``://a:`` without an ``@`` is masked in linear time."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "source": {"argument": "dsn"},
        }
    )
    hostile = "://a:" * 40_000
    started = time.perf_counter()
    query = classify_tool_call("run_sql", {"q": "SELECT 1", "dsn": hostile}, spec=spec)
    assert time.perf_counter() - started < 2.0
    assert query is not None and query.source == hostile


def test_argv_list_commands_share_the_command_length_bound() -> None:
    """A command recorded as an argv list is bounded like a command string."""
    assert _shell(["psql", "-c", "select 1"]) is not None
    assert _shell(["psql", "-c", "select 1", "x" * 40_000]) is None


def test_non_ascii_digits_are_not_row_counts() -> None:
    """``"²"`` passes ``str.isdigit`` but isn't a count."""
    spec = _spec(
        {
            "name": "q",
            "mcp": {"tool": "run_sql"},
            "sql": {"argument": "q"},
            "row_count": {"result": "n"},
        }
    )
    query = classify_tool_call("run_sql", {"q": "SELECT 1"}, json.dumps({"n": "²"}), spec=spec)
    assert query is not None and query.row_count is None
