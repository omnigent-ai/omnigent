"""Unit tests for CockroachDB schema-template bootstrap coordination."""

from __future__ import annotations

import pytest

from tests._helpers import crdb_schema_template as template


def test_start_schema_template_bootstrap_from_env_skips_xdist_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv(
        "OMNIGENT_TEST_DB_URI",
        "cockroachdb+psycopg://root@localhost:26325/defaultdb?sslmode=disable",
    )
    monkeypatch.setattr(
        template, "start_schema_template_bootstrap", lambda base_uri: started.append(base_uri)
    )
    monkeypatch.delenv("OMNIGENT_CRDB_SCHEMA_TEMPLATE", raising=False)
    template.start_schema_template_bootstrap_from_env()
    assert started == []
    assert template.template_bootstrap_is_active()


def test_start_schema_template_bootstrap_from_env_starts_on_controller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    uri = "cockroachdb+psycopg://root@localhost:26325/defaultdb?sslmode=disable"
    monkeypatch.setenv("OMNIGENT_TEST_DB_URI", uri)
    monkeypatch.setattr(
        template, "start_schema_template_bootstrap", lambda base_uri: started.append(base_uri)
    )
    monkeypatch.delenv("OMNIGENT_CRDB_SCHEMA_TEMPLATE", raising=False)
    template.start_schema_template_bootstrap_from_env()
    assert started == [uri]
    assert template.template_bootstrap_is_active()


def test_split_create_table_unique_indexes_emits_separate_creates() -> None:
    statement = """CREATE TABLE public.project_tickets (
	id BYTES NOT NULL,
	CONSTRAINT project_tickets_pkey PRIMARY KEY (id ASC),
	UNIQUE INDEX uq_project_tickets_number (workspace_id ASC, project_id ASC, number ASC),
	INDEX ix_project_tickets_created (created_at ASC)
)"""
    create_table, unique_indexes = template._split_create_table_unique_indexes(statement)
    assert "UNIQUE INDEX" not in create_table
    assert "created_at ASC)\n)" in create_table
    assert unique_indexes == [
        "CREATE UNIQUE INDEX uq_project_tickets_number "
        "ON project_tickets (workspace_id ASC, project_id ASC, number ASC)"
    ]

    trailing = """CREATE TABLE public.workflows (
	id BYTES NOT NULL,
	CONSTRAINT workflows_pkey PRIMARY KEY (id ASC),
	UNIQUE INDEX uq_workflows_user_id_name (user_id ASC, name ASC)
);"""
    create_table, unique_indexes = template._split_create_table_unique_indexes(trailing)
    assert create_table.rstrip().endswith("PRIMARY KEY (id ASC)\n);")
    assert unique_indexes == [
        "CREATE UNIQUE INDEX uq_workflows_user_id_name ON workflows (user_id ASC, name ASC)"
    ]


def test_start_rebuilds_when_a_previous_run_left_a_ready_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A leftover ready marker must not skip this run's bootstrap."""
    ready = tmp_path / "template.ready"
    ready.write_text("ready\n", encoding="utf-8")
    monkeypatch.setattr(template, "_READY_PATH", ready)
    monkeypatch.setattr(template, "_LOCK_PATH", tmp_path / "template.lock")
    monkeypatch.setattr(template, "_bootstrap_thread", None)
    monkeypatch.setattr(template, "_bootstrap_error", None)
    rebuilt: list[str] = []

    def fake_bootstrap(base_uri: str) -> None:
        rebuilt.append(base_uri)
        template._mark_template_run_ready()

    monkeypatch.setattr(template, "_bootstrap_template_under_schema_lock", fake_bootstrap)
    uri = "cockroachdb+psycopg://root@localhost:26325/defaultdb?sslmode=disable"
    template.start_schema_template_bootstrap(uri)
    template.wait_for_schema_template(uri)
    assert rebuilt == [uri]
    assert ready.exists()


def test_is_cockroach_test_uri() -> None:
    assert template.is_cockroach_test_uri(
        "cockroachdb+psycopg://root@localhost:26325/defaultdb?sslmode=disable"
    )
    assert not template.is_cockroach_test_uri(
        "postgresql+psycopg://postgres:omnigent@localhost:5432/omnigent_root"
    )
