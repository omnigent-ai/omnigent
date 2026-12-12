"""The Databricks Apps entry point honors the server config's ``sandbox:`` section.

``omnigent server`` parses ``sandbox:`` and passes the result to ``create_app``
so a deployment can offer managed sandbox hosts (``host_type: "managed"``).
The Databricks Apps entry point built ``create_app()`` without it, so the same
section in ``OMNIGENT_CONFIG`` was silently ignored and every user had to run
``omnigent host`` locally before starting a session.

Boots the real module-level entry point (``deploy/databricks/src/app.py``)
through the cold-start test's harness, with ``create_app`` replaced by a
recording mock, and reads back what reached it.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

import omnigent.connections.databricks as connections
import omnigent.stores.credential_store as credential_store
from omnigent.server.managed_hosts import ManagedSandboxDeployment
from omnigent.stores.memory_store.hindsight_store import HindsightMemoryStore
from tests.deploy.test_databricks_app_lakebase_cold_start import (  # noqa: F401 — registers the fixture
    _APP_MODULE,
    _patch_migrations,
    _stub_downstream_boot,
    boot_exit_codes,
)

_SANDBOX = {"provider": "modal", "server_url": "https://omnigent.example.com"}


def _boot_with_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: dict[str, object] | None
) -> MagicMock:
    """Boot the entry point against *config* and return the ``create_app`` mock.

    :param monkeypatch: pytest monkeypatch (env + module patching).
    :param tmp_path: Where the server config file is written.
    :param config: Server config mapping, or ``None`` for no config file.
    :returns: The recording ``create_app`` mock after the boot ran.
    """
    if config is None:
        monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
        monkeypatch.setenv(
            "OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "no-config" / "admin-credentials")
        )
    else:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(config))
        monkeypatch.setenv("OMNIGENT_CONFIG", str(path))
    _patch_migrations(monkeypatch, lambda _attempt: None)
    _stub_downstream_boot(monkeypatch)
    import omnigent.server.app as server_app

    create_app = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(server_app, "create_app", create_app)
    importlib.import_module(_APP_MODULE)
    return create_app


def test_sandbox_section_reaches_create_app(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A valid ``sandbox:`` section is parsed and handed to ``create_app``."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    create_app = _boot_with_config(monkeypatch, tmp_path, {"sandbox": _SANDBOX})

    assert exit_codes == []
    create_app.assert_called_once()
    passed = create_app.call_args.kwargs["sandbox_config"]
    assert isinstance(passed, ManagedSandboxDeployment)
    # Compare the parsed fields: the deployment object is not structurally
    # comparable, and the fields are what the launch path reads.
    (config,) = passed.configs
    assert (config.provider, config.server_url) == (_SANDBOX["provider"], _SANDBOX["server_url"])


def test_no_sandbox_section_keeps_managed_hosts_off(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without the section the boot is unchanged: managed hosts stay off."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    create_app = _boot_with_config(monkeypatch, tmp_path, None)

    assert exit_codes == []
    assert create_app.call_args.kwargs["sandbox_config"] is None
    # The app wires a memory store into its Lakebase database; memory itself is opt-in.
    assert create_app.call_args.kwargs["memory_store"] is not None


def test_invalid_sandbox_section_fails_startup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A malformed section stops the boot, matching ``omnigent server``.

    Failing here is the point: a typo must not surface as a 502 on the first
    managed session, and the app must never come up pretending the section
    was honored.
    """
    exit_codes = request.getfixturevalue("boot_exit_codes")
    with pytest.raises(SystemExit):
        _boot_with_config(monkeypatch, tmp_path, {"sandbox": "not-a-mapping"})

    assert exit_codes == [1]
    sys.modules.pop(_APP_MODULE, None)


def test_databricks_account_connection_reaches_create_app(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With OAuth client env and a cipher, owner-identity sandboxes get a token store."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_ID", "client-id")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_REDIRECT_URI", "https://app.example.com/cb")

    store = MagicMock()
    monkeypatch.setattr(credential_store, "build_secret_cipher", lambda: MagicMock())
    monkeypatch.setattr(connections, "DatabricksConnectionStore", lambda *_: store)
    create_app = _boot_with_config(monkeypatch, tmp_path, None)

    assert exit_codes == []
    kwargs = create_app.call_args.kwargs
    assert kwargs["databricks_config"].client_id == "client-id"
    assert kwargs["databricks_store"] is store


def test_databricks_account_connection_needs_a_cipher(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a credential cipher the store stays off rather than holding plaintext."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_ID", "client-id")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_REDIRECT_URI", "https://app.example.com/cb")

    monkeypatch.setattr(credential_store, "build_secret_cipher", lambda: None)
    create_app = _boot_with_config(monkeypatch, tmp_path, None)

    assert exit_codes == []
    assert create_app.call_args.kwargs["databricks_store"] is None


@pytest.mark.parametrize("routing_provider", ["external", "none", "default"])
def test_runtime_and_module_configuration_reaches_databricks_boot(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    routing_provider: str,
) -> None:
    """The module boot honors the same configured routing pair and modules as the CLI."""
    import omnigent.runtime as runtime
    from omnigent.server.smart_routing import ExternalRoutingClient, LLMRoutingClient
    from omnigent.spec import FunctionPolicySpec

    exit_codes = request.getfixturevalue("boot_exit_codes")
    monkeypatch.setattr(
        "omnigent.runtime.policies.builder._resolve_server_llm_connection", lambda _llm: None
    )
    monkeypatch.setattr(
        "omnigent.runtime.policies.builder._build_policy_llm_client", lambda *_args: MagicMock()
    )
    resolve_workspace = MagicMock(return_value=MagicMock(host="https://workspace.example.test"))
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace", resolve_workspace
    )
    config: dict[str, object] = {
        "llm": {"model": "test-judge"},
        "routing": {
            "provider": routing_provider,
            "base_url": "https://router.example.test",
            "router_name": "test-router",
        },
        "policies": {
            "deployment_budget": {
                "type": "function",
                "handler": "omnigent.policies.builtins.cost.cost_budget",
                "factory_params": {"max_cost_usd": 5.0},
            }
        },
        "policy_modules": ["example.policies"],
        "debug_router_modules": "example.debug",
        "execution_timeout": 900,
        "native_hook_allow_cache_seconds": 45,
    }
    if routing_provider == "default":
        config.pop("routing")
        config["providers"] = {"workspace": {"kind": "databricks", "profile": "deployment"}}
    create_app = _boot_with_config(monkeypatch, tmp_path, config)

    assert exit_codes == []
    assert create_app.call_args.kwargs["policy_modules"] == ["example.policies"]
    assert create_app.call_args.kwargs["debug_router_modules"] == ["example.debug"]
    assert create_app.call_args.kwargs["server_config"] == config
    caps = runtime.init.call_args.kwargs["caps"]
    assert len(caps.default_policies) == 1
    policy = caps.default_policies[0]
    assert isinstance(policy, FunctionPolicySpec)
    assert policy.name == "deployment_budget"
    assert policy.function is not None
    assert policy.function.path == "omnigent.policies.builtins.cost.cost_budget"
    assert policy.function.arguments == {"max_cost_usd": 5.0}
    assert caps.execution_timeout == 900
    assert caps.native_hook_allow_cache_seconds() == 45
    assert caps.llm.model == "test-judge"
    if routing_provider != "none":
        assert isinstance(caps.routing_backends.external, ExternalRoutingClient)
        assert isinstance(caps.routing_backends.local, LLMRoutingClient)
        assert caps.routing_client is caps.routing_backends.external
        if routing_provider == "default":
            resolve_workspace.assert_called_once_with("deployment")
            assert caps.routing_backends.external._url == (
                "https://workspace.example.test/ai-gateway/routing/v1/routes:select"
            )
            assert caps.routing_backends.external._databricks_profile == "deployment"
    else:
        assert caps.routing_backends.external is None
        assert caps.routing_backends.local is None
        assert caps.routing_client is None


@pytest.mark.parametrize("catalog_kind", ["public", "invalid", "missing_cipher"])
def test_registry_catalog_is_applied_during_databricks_boot(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    catalog_kind: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Configured catalogs mount, while invalid or unencryptable catalogs stop startup."""
    from omnigent.server import mcp_registry

    exit_codes = request.getfixturevalue("boot_exit_codes")
    catalog = tmp_path / "mcp-registry.yaml"
    catalog.write_text(
        yaml.safe_dump(
            {
                "services": [
                    {
                        "id": "tracker",
                        "title": "Tracker",
                        "url": "https://mcp.example.test/mcp",
                        "auth": "bearer" if catalog_kind == "missing_cipher" else "none",
                        "tools": ["read_ticket"],
                    }
                ],
                **({"unexpected": True} if catalog_kind == "invalid" else {}),
            }
        )
    )
    monkeypatch.setenv("OMNIGENT_MCP_REGISTRY", str(catalog))
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    if catalog_kind != "public":
        with pytest.raises(SystemExit):
            _boot_with_config(monkeypatch, tmp_path, None)
        assert exit_codes == [1]
        boot_error = capsys.readouterr().err
        if catalog_kind == "invalid":
            assert "unexpected" in boot_error
            assert "extra_forbidden" in boot_error
        else:
            assert "MCP account connections require the existing KMS or Vault cipher" in boot_error
    else:
        create_app = _boot_with_config(monkeypatch, tmp_path, None)
        assert exit_codes == []
        assert list(create_app.call_args.kwargs["mcp_registry"].services) == ["tracker"]


def test_databricks_boot_wires_hindsight_memory_store(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``memory.backend: hindsight`` constructs :class:`HindsightMemoryStore` at boot."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    created: list[tuple[str | None, str]] = []
    monkeypatch.setenv("HINDSIGHT_API_KEY", "key-from-env")
    monkeypatch.setattr(
        "omnigent.stores.memory_store.hindsight_store.create_hindsight_client",
        lambda api_url, api_key: created.append((api_url, api_key)) or object(),
    )
    config: dict[str, object] = {
        "memory": {
            "backend": "hindsight",
            "hindsight": {
                "api_url": "https://hs.example.com",
                "api_key": "env:HINDSIGHT_API_KEY",
            },
        }
    }

    create_app = _boot_with_config(monkeypatch, tmp_path, config)

    assert exit_codes == []
    assert isinstance(create_app.call_args.kwargs["memory_store"], HindsightMemoryStore)
    assert created == [("https://hs.example.com", "key-from-env")]


@pytest.mark.parametrize(
    ("memory_cfg", "expected_message"),
    [
        ({"backend": "redis"}, "Unknown memory backend"),
        ({"backend": "hindsight"}, "memory.hindsight.api_key"),
        (
            {"backend": "hindsight", "hindsight": {"api_key": "env:HINDSIGHT_API_KEY"}},
            "HINDSIGHT_API_KEY",
        ),
    ],
)
def test_databricks_boot_fails_loud_on_invalid_memory_config(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    memory_cfg: dict[str, object],
    expected_message: str,
) -> None:
    """Invalid ``memory:`` config stops Databricks startup rather than falling back."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    monkeypatch.delenv("HINDSIGHT_API_KEY", raising=False)

    with pytest.raises(SystemExit):
        _boot_with_config(monkeypatch, tmp_path, {"memory": memory_cfg})

    assert exit_codes == [1]
    assert expected_message in capsys.readouterr().err
    sys.modules.pop(_APP_MODULE, None)


def _space_store_stub() -> MagicMock:
    """The stubbed volume space-store class, after a boot ran through it."""
    import omnigent.stores.space_store.databricks_volume as volume_store

    return volume_store.DatabricksVolumeSpaceStore


def test_the_space_store_serving_predicate_counts_no_io_while_spaces_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One live predicate, bound to the serving app's own flag, off first.

    The store is built for real, against counting fakes at its external
    boundaries: while the serving flag is off, its maintenance does no Files
    API call and opens no lock session, and a live transition to on resumes
    the cleanup — the same predicate the routes consult.
    """
    import omnigent.stores.space_store.databricks_volume as volume_module
    from tests.stores.fake_databricks_files import (
        VOLUME_URI,
        FakeDatabricksFiles,
        FakeWorkspaceClient,
        InProcessLocks,
    )

    serving = {"on": False}
    files = FakeDatabricksFiles()
    locks = InProcessLocks()
    opened = []
    real_open = locks.open_lease

    def counting_open(query_name: str):  # type: ignore[no-untyped-def]
        opened.append(query_name)
        return real_open(query_name)

    locks.open_lease = counting_open  # type: ignore[method-assign]
    store = volume_module.DatabricksVolumeSpaceStore(
        VOLUME_URI,
        lock_coordinator=locks,
        workspace_client=FakeWorkspaceClient(files),
        maintain=lambda: serving["on"],
    )
    space = store.create("alice@example.com", "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data")
    handle.create_json("data/x.json", {"n": 1})
    handle.delete_tree("data")
    assert any("/.trash/" in call for call in files.calls)  # a note is pending
    # With the flag off, a committed operation runs no cleanup step: the
    # store's own writes happen, but the trash is never listed.
    files.reset_calls()
    opened.clear()
    serving["on"] = False
    store.create("alice@example.com", "Again")
    assert not any("/.trash/" in call for call in files.calls)
    assert opened == ["create_space"]  # only the create's owner lock
    # The live transition: the same operation now runs one bounded step.
    serving["on"] = True
    store.create("alice@example.com", "Third")
    assert any("/.trash/" in call for call in files.calls)
    assert "drain_trash_note" in opened
    # On: a whole-space delete's cleanup completes with the flag; off: the
    # deletion still commits, only its cleanup waits.
    doomed = store.create("alice@example.com", "Doomed")
    doomed_files = store.space_files(doomed.id)
    doomed_files.mkdirs("data")
    doomed_files.create_json("data/y.json", {"n": 1})
    assert store.delete(doomed.id) is True
    while store._drain_step():
        pass
    assert not [
        path
        for path, entry in files.tree().items()
        if not entry.is_directory and f"/spaces/{doomed.id}/" in path
    ]
    serving["on"] = False
    waiting = store.create("alice@example.com", "Waiting")
    waiting_files = store.space_files(waiting.id)
    waiting_files.mkdirs("data")
    waiting_files.create_json("data/z.json", {"n": 1})
    assert store.delete(waiting.id) is True
    assert store.get(waiting.id) is None
    assert [
        path
        for path, entry in files.tree().items()
        if not entry.is_directory and f"/spaces/{waiting.id}/" in path
    ]


def test_the_deploy_app_binds_one_serving_predicate(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The store's maintenance reads the serving app's own spaces predicate.

    The boot hands create_app the store, then binds the predicate it built to
    the store's maintenance flag — one live answer for routes and cleanup.
    """
    exit_codes = request.getfixturevalue("boot_exit_codes")
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    from types import SimpleNamespace

    _patch_migrations(monkeypatch, lambda _attempt: None)
    _stub_downstream_boot(monkeypatch)
    flag = {"on": False}
    fake_app = SimpleNamespace(state=SimpleNamespace(spaces_available=lambda: flag["on"]))

    import omnigent.server.app as server_app

    create_app_calls: list = []

    def recording_create_app(**kwargs):  # type: ignore[no-untyped-def]
        create_app_calls.append(kwargs)
        return fake_app

    monkeypatch.setattr(server_app, "create_app", recording_create_app)
    import importlib

    importlib.import_module(_APP_MODULE)

    assert exit_codes == []
    assert create_app_calls and "space_store" in create_app_calls[0]
    built = _space_store_stub().call_args
    assert built.args[0] == "dbfs:/Volumes/test/catalog/vol/spaces"
    assert built.args[1].startswith("postgresql+psycopg://")
    maintain = built.kwargs["maintain"]
    # The store's maintenance is the serving app's own predicate, read live:
    # one answer for the routes and the cleanup, flipping with the flag.
    assert callable(maintain)
    assert maintain() is False
    flag["on"] = True
    assert maintain() is True
    flag["on"] = False
    assert maintain() is False
    assert built.kwargs["workspace_client"] is not None
    assert create_app_calls[0]["space_store"] is _space_store_stub().return_value
