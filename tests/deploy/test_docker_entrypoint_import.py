"""Guard: importing the OSS Docker entrypoint has no side effects.

The Docker image runs ``python /app/entrypoint.py`` (see
``deploy/docker/Dockerfile``), so all of the boot work — config load,
Alembic migrations, store construction, ``create_app`` — lives behind
``main()`` and must not fire at import time. This test enforces that:
the module must import cleanly with ``DATABASE_URL`` unset and without
ever touching the database (``sqlalchemy.create_engine`` is wired to
blow up if called during import).
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import NoReturn
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from omnigent.errors import OmnigentError
from omnigent.planes.routes import iter_effective_routes
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.artifact_store.s3 import S3ArtifactStore
from omnigent.stores.memory_store.hindsight_store import HindsightMemoryStore
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.space_store.local import LocalSpaceStore
from tests._helpers.providers import isolate_provider_resolution

_ENTRYPOINT_MODULE = "deploy.docker.entrypoint"
_BOOT_MODULES = (
    "fastapi",
    "omnigent.db.utils",
    "omnigent.runtime",
    "omnigent.server.app",
    "omnigent.server.server_config",
    "omnigent.stores.agent_store.sqlalchemy_store",
    "omnigent.stores.artifact_store.local",
    "uvicorn",
)


@pytest.fixture
def _fresh_entrypoint_import(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Force a from-scratch import of the entrypoint, DB-unset.

    Drops any cached copy of the module, clears ``DATABASE_URL`` so the
    import can't lean on an ambient one, and trip-wires
    ``sqlalchemy.create_engine`` so any import-time DB access fails the
    test loudly rather than silently connecting.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delitem(sys.modules, _ENTRYPOINT_MODULE, raising=False)
    for module_name in _BOOT_MODULES:
        monkeypatch.delitem(sys.modules, module_name, raising=False)

    import sqlalchemy

    create_engine_calls: list[str] = []

    def _no_engine_at_import(*args: object, **kwargs: object) -> NoReturn:
        create_engine_calls.append(repr((args, kwargs)))
        raise AssertionError(
            "sqlalchemy.create_engine() must not be called while importing "
            f"{_ENTRYPOINT_MODULE} — DB work belongs in main()/build_app()."
        )

    monkeypatch.setattr(sqlalchemy, "create_engine", _no_engine_at_import)
    return create_engine_calls


def test_entrypoint_imports_without_side_effects(
    _fresh_entrypoint_import: list[str],
) -> None:
    # Importing must not raise (the old module-level code raised
    # RuntimeError here because DATABASE_URL was unset) and must not
    # have created an engine (the monkeypatched create_engine would
    # have raised AssertionError).
    module = importlib.import_module(_ENTRYPOINT_MODULE)

    # The boot entry points exist and the module is inert until called.
    assert callable(module.main)
    assert callable(module.build_app)
    assert callable(module.run_migrations)
    # No app was built at import time.
    assert not hasattr(module, "app")
    assert _fresh_entrypoint_import == []
    # Config, migrations, runtime/store wiring, and create_app all stay behind
    # build_app()/main() rather than being imported or executed at module import.
    for module_name in _BOOT_MODULES:
        assert module_name not in sys.modules


def test_run_migrations_uses_central_schema_initializer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.docker.entrypoint import run_migrations
    from omnigent.db import utils

    engine = MagicMock()
    create_engine = MagicMock(return_value=engine)
    initialize = MagicMock()
    monkeypatch.setattr(utils, "_create_engine", create_engine)
    monkeypatch.setattr(utils, "_initialize_or_verify_schema", initialize)

    run_migrations("cockroachdb://root@db/omnigent")

    normalized = "cockroachdb+psycopg://root@db/omnigent"
    create_engine.assert_called_once_with(normalized)
    initialize.assert_called_once_with(engine, normalized)
    engine.dispose.assert_called_once_with()


def test_run_migrations_preserves_sqlite_startup(tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    from deploy.docker.entrypoint import run_migrations
    from omnigent.db.utils import _get_current_db_revision, _get_head_db_revision

    database_url = f"sqlite:///{tmp_path / 'entrypoint.db'}"
    run_migrations(database_url)

    engine = create_engine(database_url)
    try:
        assert _get_current_db_revision(engine) == _get_head_db_revision(database_url)
    finally:
        engine.dispose()


# ── artifact-store resolution + selection ────────────────────────────────
# OMNIGENT_ARTIFACT_URI=s3://… selects the remote S3ArtifactStore (durable on an
# ephemeral/multi-replica deploy); anything else falls back to local. The URI is
# validated up front (must be s3://), mirroring how DATABASE_URL picks the DB.


@pytest.fixture
def _entrypoint_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Minimal env for ``_resolve_config``: a DB URL and a tmp artifact dir,
    auth disabled so it doesn't mint accounts secrets, and no ambient
    artifact-store URI (each test sets it as needed)."""
    isolate_provider_resolution(monkeypatch, tmp_path / "providers")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("{}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config_file))
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/omnigent")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.delenv("OMNIGENT_ARTIFACT_URI", raising=False)
    monkeypatch.delenv("OMNIGENT_MCP_REGISTRY", raising=False)


def test_resolve_config_captures_s3_artifact_uri(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.docker.entrypoint import _resolve_config

    monkeypatch.setenv("OMNIGENT_ARTIFACT_URI", "s3://my-bucket/artifacts")
    assert _resolve_config().artifact_store_uri == "s3://my-bucket/artifacts"


def test_resolve_config_defaults_to_no_remote_store(_entrypoint_env: None) -> None:
    from deploy.docker.entrypoint import _resolve_config

    assert _resolve_config().artifact_store_uri is None


def test_resolve_config_rejects_non_s3_artifact_uri(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.docker.entrypoint import _resolve_config

    monkeypatch.setenv("OMNIGENT_ARTIFACT_URI", "gs://my-bucket")
    with pytest.raises(RuntimeError, match="s3://"):
        _resolve_config()


@pytest.mark.parametrize(
    ("artifact_store_uri", "expected_type"),
    [
        ("s3://my-bucket/artifacts", S3ArtifactStore),
        (None, LocalArtifactStore),
    ],
)
def test_select_artifact_store(
    tmp_path: Path, artifact_store_uri: str | None, expected_type: type
) -> None:
    from deploy.docker.entrypoint import _ResolvedConfig, _select_artifact_store

    resolved = _ResolvedConfig(
        cfg={},
        database_url="postgresql://u:p@localhost/omnigent",
        artifact_dir=tmp_path,
        artifact_store_uri=artifact_store_uri,
        host="0.0.0.0",
        port=8000,
    )
    assert isinstance(_select_artifact_store(resolved), expected_type)


@pytest.mark.parametrize(
    ("artifact_store_uri", "space_location", "expected"),
    [
        (None, None, "artifacts/spaces"),
        (None, "/srv/spaces", "/srv/spaces"),
        # A remote store's artifact_dir is scratch, so spaces need their own location.
        ("s3://my-bucket/artifacts", None, None),
        ("s3://my-bucket/artifacts", "/srv/spaces", "/srv/spaces"),
    ],
)
def test_space_location(
    tmp_path: Path,
    artifact_store_uri: str | None,
    space_location: str | None,
    expected: str | None,
) -> None:
    from deploy.docker.entrypoint import _ResolvedConfig, _space_location

    resolved = _ResolvedConfig(
        cfg={"space_location": space_location} if space_location else {},
        database_url="postgresql://u:p@localhost/omnigent",
        artifact_dir=tmp_path / "artifacts",
        artifact_store_uri=artifact_store_uri,
        host="0.0.0.0",
        port=8000,
    )
    if expected is not None and not expected.startswith("/"):
        expected = str(tmp_path / expected)
    assert _space_location(resolved) == expected


# ── config wiring parity with `omnigent server` ───────────────────────────
# build_app on a migrated SQLite DB must honour the same config keys the CLI
# passes to create_app / RuntimeCaps, rather than silently dropping them.


def _build_app_from_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_yaml: str
) -> FastAPI:
    from deploy.docker.entrypoint import _resolve_config, build_app, run_migrations

    (tmp_path / "config.yaml").write_text(config_yaml)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'entrypoint.db'}")
    resolved = _resolve_config()
    run_migrations(resolved.database_url)
    return build_app(resolved).app


def test_build_app_passes_configured_policy_and_debug_router_modules(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.runtime import get_caps
    from omnigent.server import app as server_app

    create_app_kwargs: dict[str, object] = {}
    real_create_app = server_app.create_app

    def _recording_create_app(**kwargs: object) -> FastAPI:
        create_app_kwargs.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(server_app, "create_app", _recording_create_app)

    app = _build_app_from_config(
        monkeypatch,
        tmp_path,
        "native_hook_allow_cache_seconds: 45\n"
        "policy_modules: [acme.policies]\n"
        "debug_router_modules: [tests._helpers.runner_lifecycle_controls]\n",
    )

    # policy_modules feed load_registry in the lifespan, so assert the handoff.
    assert create_app_kwargs["policy_modules"] == ["acme.policies"]
    cache_seconds = get_caps().native_hook_allow_cache_seconds
    assert cache_seconds is not None and cache_seconds() == 45.0
    assert "/__runner_lifecycle/state/{runner_id}" in {
        route.path for route in iter_effective_routes(app.routes)
    }


def test_build_app_wires_both_routing_backends(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.runtime import get_caps
    from omnigent.server.smart_routing import ExternalRoutingClient, LLMRoutingClient

    # Stub the policy-LLM plumbing so the built-in judge needs no credential.
    monkeypatch.setattr(
        "omnigent.runtime.policies.builder._resolve_server_llm_connection",
        lambda server_llm: None,
    )
    monkeypatch.setattr(
        "omnigent.runtime.policies.builder._build_policy_llm_client",
        lambda server_llm, connection: MagicMock(),
    )

    _build_app_from_config(
        monkeypatch,
        tmp_path,
        "llm: {model: test-judge}\n"
        "routing:\n"
        "  provider: external\n"
        "  base_url: https://router.example.test/ai-gateway/routing/v1\n"
        "  router_name: task_v1\n"
        "  model_prefix: [databricks-, system.ai.]\n",
    )

    caps = get_caps()
    assert caps.routing_backends is not None
    assert isinstance(caps.routing_backends.external, ExternalRoutingClient)
    assert isinstance(caps.routing_backends.local, LLMRoutingClient)
    assert caps.routing_client is caps.routing_backends.external
    assert caps.routing_settings.model_prefixes == ("databricks-", "system.ai.")
    assert caps.native_hook_allow_cache_seconds is None


@pytest.mark.parametrize(
    ("cfg", "expected_timeout"),
    [
        ({"execution_timeout": 86_400}, 86_400),
        ({}, 7_200),
    ],
)
def test_resolve_execution_timeout(cfg: dict[str, int], expected_timeout: int) -> None:
    from deploy.docker.entrypoint import _resolve_execution_timeout

    assert _resolve_execution_timeout(cfg) == expected_timeout


# ── MCP registry wiring ───────────────────────────────────────────────────
# OMNIGENT_MCP_REGISTRY must mount the managed-MCP routes in the container,
# exactly as it does under `omnigent server`.


@pytest.mark.parametrize("catalog_kind", ["public", "invalid", "missing_cipher"])
def test_build_app_mounts_mcp_registry_from_env(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalog_kind: str
) -> None:
    from omnigent.server import mcp_registry

    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    auth = "bearer" if catalog_kind == "missing_cipher" else "none"
    registry_file = tmp_path / "mcp-registry.yaml"
    registry_file.write_text(
        "services:\n"
        "  - id: tracker\n"
        "    title: Tracker\n"
        "    url: https://mcp.example.test/mcp\n"
        f"    auth: {auth}\n"
        "    tools: [read_ticket]\n"
    )
    if catalog_kind == "invalid":
        registry_file.write_text("unexpected: true\n")
    monkeypatch.setenv("OMNIGENT_MCP_REGISTRY", str(registry_file))

    if catalog_kind == "invalid":
        with pytest.raises(ValidationError) as error:
            _build_app_from_config(monkeypatch, tmp_path, "{}\n")
        assert any(
            entry["loc"] == ("unexpected",) and entry["type"] == "extra_forbidden"
            for entry in error.value.errors()
        )
        return
    if catalog_kind == "missing_cipher":
        with pytest.raises(
            ValueError, match="MCP account connections require the existing KMS or Vault cipher"
        ):
            _build_app_from_config(monkeypatch, tmp_path, "{}\n")
        return

    app = _build_app_from_config(monkeypatch, tmp_path, "{}\n")

    assert list(app.state.mcp_registry.services) == ["tracker"]
    assert "/v1/mcp-registry/services" in {
        route.path for route in iter_effective_routes(app.routes)
    }


# ── memory store wiring ──────────────────────────────────────────────────
# build_app must honor `memory:` in config.yaml rather than hardcoding
# SqlAlchemyMemoryStore, and must fail startup loud on invalid config.


def test_build_app_defaults_memory_store_to_sqlalchemy(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.server import app as server_app

    create_app_kwargs: dict[str, object] = {}
    real_create_app = server_app.create_app

    def _recording_create_app(**kwargs: object) -> FastAPI:
        create_app_kwargs.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(server_app, "create_app", _recording_create_app)

    _build_app_from_config(monkeypatch, tmp_path, "{}\n")

    assert isinstance(create_app_kwargs["memory_store"], SqlAlchemyMemoryStore)


# build_app must give create_app a space store, as the CLI does: without one the
# spaces feature never turns on, whatever OMNIGENT_FEATURES says.


@pytest.mark.parametrize(
    ("config_yaml", "features", "location", "enabled"),
    [
        ("{}\n", "spaces", "artifacts/spaces", True),
        ("{}\n", "", "artifacts/spaces", False),
        ("space_location: kept-spaces\n", "spaces", "kept-spaces", True),
    ],
)
def test_build_app_wires_space_store(
    _entrypoint_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_yaml: str,
    features: str,
    location: str,
    enabled: bool,
) -> None:
    from omnigent.server import app as server_app

    monkeypatch.setenv("OMNIGENT_FEATURES", features)
    create_app_kwargs: dict[str, object] = {}
    real_create_app = server_app.create_app

    def _recording_create_app(**kwargs: object) -> FastAPI:
        create_app_kwargs.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(server_app, "create_app", _recording_create_app)

    app = _build_app_from_config(monkeypatch, tmp_path, config_yaml)

    space_store = create_app_kwargs["space_store"]
    assert isinstance(space_store, LocalSpaceStore)
    # A relative space_location resolves beside the config file, as under the CLI.
    assert space_store.storage_location == str(tmp_path / location)
    assert app.state.spaces_available() is enabled
    # With spaces off the store creates nothing on the volume.
    assert (tmp_path / location).is_dir() is enabled


def test_build_app_wires_hindsight_memory_store(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.server import app as server_app

    created: list[tuple[str | None, str]] = []
    monkeypatch.setenv("HINDSIGHT_API_KEY", "key-from-env")
    monkeypatch.setattr(
        "omnigent.stores.memory_store.hindsight_store.create_hindsight_client",
        lambda api_url, api_key: created.append((api_url, api_key)) or object(),
    )

    create_app_kwargs: dict[str, object] = {}
    real_create_app = server_app.create_app

    def _recording_create_app(**kwargs: object) -> FastAPI:
        create_app_kwargs.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(server_app, "create_app", _recording_create_app)

    _build_app_from_config(
        monkeypatch,
        tmp_path,
        "memory:\n"
        "  backend: hindsight\n"
        "  hindsight:\n"
        "    api_url: https://hs.example.com\n"
        "    api_key: env:HINDSIGHT_API_KEY\n",
    )

    assert isinstance(create_app_kwargs["memory_store"], HindsightMemoryStore)
    assert created == [("https://hs.example.com", "key-from-env")]


@pytest.mark.parametrize(
    ("config_yaml", "expected_error", "match"),
    [
        ("memory:\n  backend: redis\n", ValueError, "Unknown memory backend"),
        ("memory:\n  backend: hindsight\n", ValueError, r"memory\.hindsight\.api_key"),
        ("memory: hindsight\n", ValueError, "Invalid 'memory' section"),
        (
            "memory:\n  backend: hindsight\n  hindsight:\n    api_key: env:HINDSIGHT_API_KEY\n",
            OmnigentError,
            "HINDSIGHT_API_KEY",
        ),
    ],
)
def test_build_app_fails_loud_on_invalid_memory_config(
    _entrypoint_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_yaml: str,
    expected_error: type[Exception],
    match: str,
) -> None:
    monkeypatch.delenv("HINDSIGHT_API_KEY", raising=False)
    with pytest.raises(expected_error, match=match):
        _build_app_from_config(monkeypatch, tmp_path, config_yaml)
