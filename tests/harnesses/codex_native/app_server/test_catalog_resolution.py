"""Catalog resolution tests for Codex app server."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexLaunchModels,
    NativeCodexLaunch,
    ProfileListingOutcome,
    build_codex_native_server,
    codex_launch_models,
    codex_profile_servable_models,
)

# Bound at import, before the package conftest stubs it for every test.
from omnigent.harnesses.codex_native.app_server import (
    _codex_catalog_models as _installed_codex_catalog_models,
)
from omnigent.models import model_catalog_store
from tests._helpers.polling import poll_until_async


@pytest.fixture
def _databricks_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Seed a fresh Codex catalog for the ``prof`` shape that a profile launch must ignore."""
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text("[prof]\nhost = https://h.example.com/\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    fingerprint = app_server.codex_catalog_fingerprint(
        NativeCodexLaunch([], None, "prof"), codex_path=sys.executable
    )
    model_catalog_store.write_catalog(
        "codex-native",
        fingerprint,
        [
            {"id": "gpt-1.2-test", "model": "system.ai.gpt-1-2-test"},
            {"id": "custom-picker", "model": "custom_catalog.schema.model"},
        ],
    )
    return fingerprint


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("gpt-1.2-test", "system.ai.gpt-1-2-test"),
        ("databricks-gpt-1-2-test", "system.ai.gpt-1-2-test"),
        ("custom-picker", "custom-picker"),
        (None, "system.ai.gpt-1-2-test"),
    ],
)
def test_build_codex_native_server_resolves_the_model_from_the_workspace(
    _databricks_catalog: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: str | None,
    expected: str,
) -> None:
    """A profile launch pins the workspace's served id; a stored Codex row never stands in."""
    from types import SimpleNamespace

    credentials = Mock(return_value=SimpleNamespace(token="tok"))
    discovery = Mock(return_value=("system.ai.gpt-1-2-test",))
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace", credentials
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_codex_models", discovery
    )
    monkeypatch.setenv("DATABRICKS_HOST", "https://ambient.example.com")

    server = build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model=requested,
        profile="prof",
        bridge_dir=tmp_path / "bridge",
        codex_path=sys.executable,
    )

    discovery.assert_called_once_with("https://h.example.com", "tok")
    assert f'model="{expected}"' in server.config_overrides
    assert server.env["DATABRICKS_HOST"] == "https://h.example.com"
    overrides = "\n".join(server.config_overrides)
    assert "https://h.example.com/ai-gateway/codex/v1" in overrides
    assert 'databricks auth token --profile \\"prof\\"' in overrides


_PROFILE = "prof"
_PROFILE_HOST = "https://h.example.com"
_PROFILE_STORE_HARNESS = "codex-native-databricks-profile"
_LIVE_ROWS = [
    {"id": "system.ai.gpt-5-6-sol", "model": "system.ai.gpt-5-6-sol", "isDefault": True},
    {"id": "system.ai.gpt-5-5", "model": "system.ai.gpt-5-5"},
]
_GPT_5_ROWS = [{"id": "system.ai.gpt-5-5", "model": "system.ai.gpt-5-5", "isDefault": True}]


class _Workspace:
    """A profile's workspace answering model-services listings from memory."""

    def __init__(self) -> None:
        self.served: tuple[str, ...] = ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5")
        self.failing = False
        self.requests: list[httpx.Request] = []
        # When set, each listing waits for it, holding the probe in flight.
        self.release: threading.Event | None = None

    def answer(self, request: httpx.Request) -> httpx.Response:
        """Record one listing request and answer it with ``served`` or a server error."""
        self.requests.append(request)
        if self.release is not None:
            self.release.wait(timeout=5)
        if self.failing:
            return httpx.Response(500, json={"error_code": "INTERNAL_ERROR"})
        services = [
            {"name": f"model-services/{model}", "supported_api_types": ["codex/v1/responses"]}
            for model in self.served
        ]
        return httpx.Response(200, json={"model_services": services})


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Workspace:
    """
    A profile whose workspace listing is answered by an in-memory HTTP transport.

    Sign-in is faked at the credentials resolver and the listing's HTTP client
    gets the transport, so every request the launch makes reaches ``answer``.
    The shared store lives under ``tmp_path``.
    """
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(f"[{_PROFILE}]\nhost = {_PROFILE_HOST}/\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda _profile: SimpleNamespace(token="tok"),
    )
    workspace = _Workspace()
    transport = httpx.MockTransport(workspace.answer)
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(**{**kwargs, "transport": transport})
    )
    return workspace


def test_build_codex_native_server_pins_the_listed_models_without_listing(
    workspace: _Workspace, tmp_path: Path
) -> None:
    """Ids the caller already listed pin the launch model with no workspace request."""
    server = build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model=None,
        profile=_PROFILE,
        servable_models=("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5"),
        servable_host=_PROFILE_HOST,
        bridge_dir=tmp_path / "bridge",
        codex_path=sys.executable,
    )

    assert 'model="system.ai.gpt-5-6-sol"' in server.config_overrides
    assert workspace.requests == []


def _age_store_entry() -> None:
    """Backdate the profile's stored list past its freshness budget."""
    path = model_catalog_store.catalog_path(_PROFILE_STORE_HARNESS, _profile_fingerprint())
    aged = path.stat().st_mtime - model_catalog_store.CATALOG_STALE_AFTER_S - 60
    os.utime(path, (aged, aged))


@pytest.mark.parametrize(
    ("failing", "served", "expected"),
    [
        pytest.param(
            False,
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5"),
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5"),
            id="relisted",
        ),
        pytest.param(False, (), (), id="relisted-empty-pins-nothing"),
        pytest.param(True, (), ("system.ai.gpt-5-5",), id="relist-failed-serves-stored"),
    ],
)
async def test_profile_servable_models_relists_a_stale_store_before_pinning(
    workspace: _Workspace,
    failing: bool,
    served: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    """A stale stored list is re-listed for the default pick; a failed one keeps it."""
    model_catalog_store.write_catalog(_PROFILE_STORE_HARNESS, _profile_fingerprint(), _GPT_5_ROWS)
    _age_store_entry()
    workspace.failing = failing
    workspace.served = served

    assert await codex_profile_servable_models(_PROFILE) == expected
    assert len(workspace.requests) == 1


async def test_empty_listing_replaces_a_stale_entry_so_later_launches_stop_relisting(
    workspace: _Workspace,
) -> None:
    """A stored empty listing ends the re-listing of a stale entry."""
    model_catalog_store.write_catalog(_PROFILE_STORE_HARNESS, _profile_fingerprint(), _GPT_5_ROWS)
    _age_store_entry()
    workspace.served = ()

    stale_launch = await _launch_models()

    assert stale_launch is not None
    assert (stale_launch.rows, stale_launch.stale) == (_GPT_5_ROWS, True)
    await poll_until_async(
        lambda: (
            model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, _profile_fingerprint()) == []
        )
    )
    for _ in range(2):
        launched = await _launch_models()
        assert launched is not None and launched.rows == []
    assert len(workspace.requests) == 1


def _profile_fingerprint() -> str:
    """The store key a profile launch uses for this workspace."""
    return model_catalog_store.fingerprint_of(_PROFILE, _PROFILE_HOST)


async def _launch_models(*, reload: bool = False) -> CodexLaunchModels | None:
    """Resolve the models of the profile's launch shape."""
    return await codex_launch_models(launch=NativeCodexLaunch([], None, _PROFILE), reload=reload)


async def test_back_to_back_profile_launches_list_the_workspace_once(
    workspace: _Workspace,
) -> None:
    """The second launch of a profile reads the stored list, not the workspace."""
    first = await _launch_models()
    second = await _launch_models()

    assert first is not None and first.rows == _LIVE_ROWS
    assert second is not None and second.rows == _LIVE_ROWS
    assert len(workspace.requests) == 1


async def test_stale_profile_listing_serves_at_once_and_refreshes_once_in_background(
    workspace: _Workspace,
) -> None:
    """A stale stored list serves now with ``stale=True``; one background listing replaces it."""
    fingerprint = _profile_fingerprint()
    model_catalog_store.write_catalog(_PROFILE_STORE_HARNESS, fingerprint, _GPT_5_ROWS)
    path = model_catalog_store.catalog_path(_PROFILE_STORE_HARNESS, fingerprint)
    aged = path.stat().st_mtime - model_catalog_store.CATALOG_STALE_AFTER_S - 60
    os.utime(path, (aged, aged))

    served = await _launch_models()

    assert served is not None
    assert (served.rows, served.stale) == (_GPT_5_ROWS, True)
    await poll_until_async(
        lambda: model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, fingerprint) == _LIVE_ROWS
    )
    assert len(workspace.requests) == 1
    fresh = await _launch_models()
    assert fresh is not None
    assert (fresh.rows, fresh.stale) == (_LIVE_ROWS, False)
    assert len(workspace.requests) == 1


async def test_failed_profile_listing_is_not_stored_so_the_next_launch_lists_again(
    workspace: _Workspace,
) -> None:
    """A failed listing with no cached copy stores nothing; the next launch asks the workspace."""
    workspace.failing = True

    failed = await _launch_models()

    assert failed is None
    fingerprint = _profile_fingerprint()
    assert model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, fingerprint) is None
    assert not model_catalog_store.catalog_path(_PROFILE_STORE_HARNESS, fingerprint).exists()
    workspace.failing = False

    live = await _launch_models()

    assert live is not None
    assert (live.rows, live.cached_fallback) == (_LIVE_ROWS, False)
    assert len(workspace.requests) == 2


async def test_launch_that_joins_a_failed_stale_refresh_gets_its_failure(
    workspace: _Workspace,
) -> None:
    """A launch that joins a failed refresh gets its failure instead of listing again."""
    fingerprint = _profile_fingerprint()
    model_catalog_store.write_catalog(_PROFILE_STORE_HARNESS, fingerprint, _GPT_5_ROWS)
    _age_store_entry()
    workspace.failing = True
    workspace.release = threading.Event()
    launch = NativeCodexLaunch([], None, _PROFILE)
    refreshing, joining = ProfileListingOutcome(), ProfileListingOutcome()

    # The stale list serves at once and starts the refresh, held at the workspace.
    served = await codex_launch_models(launch=launch, outcome=refreshing, host=_PROFILE_HOST)
    assert served is not None and served.stale
    await poll_until_async(lambda: len(workspace.requests) == 1)
    joined = asyncio.create_task(
        codex_launch_models(launch=launch, reload=True, outcome=joining, host=_PROFILE_HOST)
    )
    # With the host given, the joining launch reaches the in-flight probe in one step.
    await asyncio.sleep(0)
    assert not joined.done() and not refreshing.listed
    workspace.release.set()
    models = await joined

    # No cached copy exists, so both launches learn the listing failed with nothing to pin.
    expected = ProfileListingOutcome(listed=True, failed=True, fallback_ids=())
    assert refreshing == expected
    assert joining == expected
    assert models is None
    assert len(workspace.requests) == 1
    assert model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, fingerprint) == _GPT_5_ROWS


async def test_profile_reload_relists_the_workspace_and_replaces_the_stored_list(
    workspace: _Workspace,
) -> None:
    """A reload bypasses a fresh stored list and stores what the workspace serves now."""
    first = await _launch_models()
    assert first is not None and first.rows == _LIVE_ROWS
    workspace.served = ("system.ai.gpt-5-6-sol",)
    expected = [
        {"id": "system.ai.gpt-5-6-sol", "model": "system.ai.gpt-5-6-sol", "isDefault": True}
    ]

    reloaded = await _launch_models(reload=True)

    assert reloaded is not None and reloaded.rows == expected
    assert (
        model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, _profile_fingerprint())
        == expected
    )
    assert len(workspace.requests) == 2


_GPT_6_1_FIRST_ROWS = [
    {"id": "system.ai.gpt-6-1-sol", "model": "system.ai.gpt-6-1-sol", "isDefault": True},
    {"id": "system.ai.gpt-5-6-sol", "model": "system.ai.gpt-5-6-sol"},
]


@pytest.mark.parametrize(
    ("served", "cached_listing", "expected_rows", "stored_rows", "cached_fallback"),
    [
        pytest.param(
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-6-1-sol"),
            None,
            _GPT_6_1_FIRST_ROWS,
            _GPT_6_1_FIRST_ROWS,
            False,
            id="live",
        ),
        pytest.param((), ["system.ai.gpt-5-6-sol"], [], [], False, id="empty-live-ignores-cache"),
        pytest.param(
            None,
            ["system.ai.gpt-5-6-sol", "system.ai.gpt-6-1-sol"],
            _GPT_6_1_FIRST_ROWS,
            None,
            True,
            id="cache",
        ),
        pytest.param(None, None, None, None, False, id="no-listing"),
        pytest.param(None, ValueError("bad state"), None, None, False, id="cache-unreadable"),
    ],
)
async def test_codex_launch_models_reads_live_then_cached_listing(
    workspace: _Workspace,
    monkeypatch: pytest.MonkeyPatch,
    served: tuple[str, ...] | None,
    cached_listing: list[str] | ValueError | None,
    expected_rows: list[dict[str, object]] | None,
    stored_rows: list[dict[str, object]] | None,
    cached_fallback: bool,
) -> None:
    """A live listing decides, even when empty; a failed read serves the cache, unstored."""
    from omnigent.harnesses.codex_native import app_server

    # Either listing comes back in the installed Codex's catalog order.
    monkeypatch.setattr(
        app_server,
        "_codex_catalog_models",
        lambda: [
            {"slug": "gpt-6.1-sol", "priority": 1, "visibility": "list"},
            {"slug": "gpt-5.6-sol", "priority": 5, "visibility": "list"},
        ],
    )
    workspace.failing = served is None
    workspace.served = served or ()
    read_cached_state = Mock(return_value=None)
    if isinstance(cached_listing, Exception):
        read_cached_state.side_effect = cached_listing
    elif cached_listing is not None:
        read_cached_state.return_value = SimpleNamespace(codex_models=cached_listing)
    monkeypatch.setattr("omnigent.onboarding.ucode_state.read_ucode_state", read_cached_state)

    models = await _launch_models()

    assert (models.rows if models is not None else None) == expected_rows
    assert models is None or models.cached_fallback is cached_fallback
    assert (
        model_catalog_store.read_catalog(_PROFILE_STORE_HARNESS, _profile_fingerprint())
        == stored_rows
    )
    assert len(workspace.requests) == 1
    if served is None:
        read_cached_state.assert_called_once_with(_PROFILE_HOST)
    else:
        read_cached_state.assert_not_called()


@pytest.mark.parametrize(
    ("codex_path", "catalog", "expected"),
    [
        pytest.param(None, None, [], id="no-codex"),
        pytest.param("/bin/codex", None, [], id="unreadable"),
        pytest.param(
            "/bin/codex",
            {"models": [{"slug": "gpt-6.1-sol"}]},
            [{"slug": "gpt-6.1-sol"}],
            id="read",
        ),
    ],
)
def test_codex_catalog_models_reads_the_installed_codex(
    monkeypatch: pytest.MonkeyPatch,
    codex_path: str | None,
    catalog: dict[str, object] | None,
    expected: list[object],
) -> None:
    """The ordering source is the installed Codex's own catalog, empty when unreadable."""
    from omnigent.harnesses.codex_native import app_server

    read_catalog = Mock(return_value=catalog)
    monkeypatch.setattr(app_server, "_find_codex_cli", lambda: codex_path)
    monkeypatch.setattr(app_server, "read_codex_model_catalog", read_catalog)

    assert _installed_codex_catalog_models() == expected
    assert read_catalog.called is (codex_path is not None)


@pytest.mark.parametrize(
    "gateway_host",
    [
        pytest.param(Mock(side_effect=ConnectionError("token endpoint unreachable")), id="raises"),
        pytest.param(Mock(return_value=None), id="no-host"),
    ],
)
async def test_codex_launch_models_is_none_without_a_profile_host(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch, gateway_host: Mock
) -> None:
    """A profile whose workspace host cannot resolve has no listing to read."""
    from omnigent.harnesses.codex_native import app_server

    monkeypatch.setattr(app_server, "_databricks_gateway_host", gateway_host)

    assert await _launch_models() is None
    assert workspace.requests == []


def test_resolve_databricks_codex_model_matches_servable_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The codex launch model resolves against what the workspace serves.

    An unset model takes the newest servable id; a legacy ``databricks-``
    override resolves to the served ``system.ai.`` id for that same model; and a
    model the workspace does not serve passes through untouched (the gateway's
    error beats a silent substitution).
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    from omnigent.harnesses.codex_native.app_server import _resolve_databricks_codex_model

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "databrickscfg"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    servable = ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-6-luna")
    with (
        patch(
            "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
            return_value=SimpleNamespace(token="tok"),
        ),
        patch(
            "omnigent.models.databricks_model_discovery.discover_databricks_codex_models",
            return_value=servable,
        ),
    ):
        assert (
            _resolve_databricks_codex_model("https://h.example.com", "prof", None)
            == "system.ai.gpt-5-6-sol"
        )
        assert (
            _resolve_databricks_codex_model(
                "https://h.example.com", "prof", "databricks-gpt-5-6-luna"
            )
            == "system.ai.gpt-5-6-luna"
        )
        assert (
            _resolve_databricks_codex_model("https://h.example.com", "prof", "databricks-gpt-9-9")
            == "databricks-gpt-9-9"
        )


def test_resolve_databricks_codex_model_discovery_failure_warns_without_traceback(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ucode-state fallback warns in one actionable line, frame-free."""
    import logging
    from unittest.mock import patch

    from omnigent.harnesses.codex_native.app_server import _resolve_databricks_codex_model

    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "databrickscfg"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))

    def _raise(profile: str | None) -> None:
        raise OSError(
            "token-less profile; run `databricks auth login --profile prof` "
            "to refresh the OAuth session"
        )

    with (
        patch(
            "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
            side_effect=_raise,
        ),
        patch("omnigent.onboarding.ucode_state.read_ucode_state", return_value=None),
        caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.app_server"),
    ):
        resolved = _resolve_databricks_codex_model(
            "https://h.example.com", "prof", "databricks-gpt-9-9"
        )

    assert resolved == "databricks-gpt-9-9"
    warning = next(
        r for r in caplog.records if "live Databricks model discovery failed" in r.getMessage()
    )
    assert not warning.exc_info, (
        "a recoverable ucode-state fallback must not log a traceback at WARNING; "
        "host logging mirrors it to the user's terminal"
    )
    assert "databricks auth login --profile prof" in warning.getMessage()
