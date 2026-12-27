"""Tests for the ``frame-ancestors`` policy on the web UI shell.

The shell is served through ``_SPAStaticFiles``. Every HTML response from that
mount carries a ``Content-Security-Policy`` framing policy; static assets don't.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from omnigent.server import app as app_module
from omnigent.server.app import _SPAStaticFiles

_DEFAULT_POLICY = "frame-ancestors 'self' vscode-webview: vscode-file:"


@pytest.fixture(autouse=True)
def _fresh_policy_cache(monkeypatch: pytest.MonkeyPatch):
    # The policy is cached per setting value; start each test from a cold cache.
    app_module._web_ui_frame_ancestors_policy.cache_clear()
    monkeypatch.delenv("OMNIGENT_FRAME_ANCESTORS", raising=False)
    yield
    app_module._web_ui_frame_ancestors_policy.cache_clear()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    (tmp_path / "index.html").write_text("<html><head></head><body>shell</body></html>")
    (tmp_path / "page.html").write_text("<html><body>page</body></html>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-abc.js").write_text("console.log(1)")
    app = Starlette(routes=[Mount("/", app=_SPAStaticFiles(directory=str(tmp_path), html=True))])
    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/?prompt=%21id",
        "/index.html",
        "/c/abc123?prompt=%21id",  # SPA history fallback
        "/page.html",  # other HTML file served from disk
    ],
)
def test_html_responses_limit_framing(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == _DEFAULT_POLICY


def test_revalidated_shell_limits_framing(client: TestClient) -> None:
    etag = client.get("/").headers["etag"]
    response = client.get("/", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["content-security-policy"] == _DEFAULT_POLICY


def test_revalidated_html_file_limits_framing(client: TestClient) -> None:
    # A 304 has no Content-Type, so the HTML check must also look at the path.
    etag = client.get("/page.html").headers["etag"]
    response = client.get("/page.html", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["content-security-policy"] == _DEFAULT_POLICY


def test_assets_are_unchanged(client: TestClient) -> None:
    response = client.get("/assets/index-abc.js")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_configured_sources_are_added(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "OMNIGENT_FRAME_ANCESTORS", "https://embed.example.com, https://*.example.org 'self'"
    )
    policy = client.get("/").headers["content-security-policy"]
    assert policy == (
        "frame-ancestors 'self' vscode-webview: vscode-file: "
        "https://embed.example.com https://*.example.org"
    )


def test_configured_sources_cannot_add_another_directive(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "OMNIGENT_FRAME_ANCESTORS",
        "https://a.example;script-src https://b.example bad'quote x\x01y",
    )
    policy = client.get("/").headers["content-security-policy"]
    assert ";" not in policy
    assert policy.startswith("frame-ancestors 'self' vscode-webview: vscode-file:")
    assert "bad'quote" not in policy
    assert "https://a.example" not in policy


@pytest.mark.parametrize("setting", ["*", "off", "OFF", "https://vscode.dev *"])
def test_wildcard_or_off_turns_the_restriction_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    # CSP "*" matches only network schemes, so no header is the only way to let
    # file:// and sandboxed-iframe embedders frame the UI.
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", setting)
    response = client.get("/")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_dropped_entries_warn_once_and_are_not_added(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://vscode.dev; https://ok.example")
    with caplog.at_level(logging.WARNING, logger=app_module.__name__):
        client.get("/")
        client.get("/index.html")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "'https://vscode.dev;'" in warnings[0].getMessage()
    policy = client.get("/").headers["content-security-policy"]
    assert policy == _DEFAULT_POLICY + " https://ok.example"


def test_effective_policy_is_logged_once(caplog: pytest.LogCaptureFixture, monkeypatch) -> None:
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://embed.example.com")
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        app_module._web_ui_frame_ancestors_policy("https://embed.example.com")
        app_module._web_ui_frame_ancestors_policy("https://embed.example.com")
    messages = [
        r.getMessage() for r in caplog.records if "frame-ancestors policy" in r.getMessage()
    ]
    assert messages == [
        f"Web UI frame-ancestors policy: {_DEFAULT_POLICY} https://embed.example.com"
    ]


@pytest.mark.asyncio
async def test_lifespan_logs_the_startup_policy(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://lifespan.example.com")
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
    )
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        async with app.router.lifespan_context(app):
            pass
    assert any(
        r.getMessage()
        == f"Web UI frame-ancestors policy: {_DEFAULT_POLICY} https://lifespan.example.com"
        for r in caplog.records
    )
