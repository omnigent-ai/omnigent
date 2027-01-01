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
    template.start_schema_template_bootstrap_from_env()
    assert started == []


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
    template.start_schema_template_bootstrap_from_env()
    assert started == [uri]


def test_is_cockroach_test_uri() -> None:
    assert template.is_cockroach_test_uri(
        "cockroachdb+psycopg://root@localhost:26325/defaultdb?sslmode=disable"
    )
    assert not template.is_cockroach_test_uri(
        "postgresql+psycopg://postgres:omnigent@localhost:5432/omnigent_root"
    )
