"""Guard route ownership across optional routers and auth modes a single app cannot expose."""

import json
from pathlib import Path

import pytest

from omnigent.connections.databricks import DatabricksConnectionStore
from omnigent.connections.github import GithubConnectionStore
from omnigent.planes.routes import (
    PROJECT_ROUTE_HANDLERS,
    PROJECT_SERVED_NOW,
    SHARED_ROUTES,
    iter_effective_routes,
    record_route_planes,
    route_identity,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as app_module
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.databricks_app import DatabricksConfig
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.github_app import GitHubAppConfig
from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig
from omnigent.server.oidc import OIDCConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from omnigent.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.space_store.local import LocalSpaceStore

# Representative subsets catch ownership mistakes without rejecting new project URLs.
PROJECT_PATHS = frozenset(
    {
        "/v1/factory/shared-with-me",
        "/v1/factory/updates",
        "/v1/projects",
        "/v1/projects/{project_id}/factory",
        "/v1/projects/{project_id}/memory/search",  # Requires the optional memory store.
        "/v1/projects/{project_id}/tickets",
    }
)
SESSION_PATHS = frozenset({"/v1/sessions", "/v1/hosts", "/v1/sessions/projects"})


def _build_route_app(db_uri: str, root: Path, source: str, *, plane="all"):
    artifacts = LocalArtifactStore(str(root / "artifacts"))
    accounts = SqlAlchemyAccountStore(db_uri)
    if source == "accounts":
        auth = UnifiedAuthProvider(
            source="accounts",
            accounts_config=AccountsConfig(
                cookie_secret=b"route-inventory-key" * 2,
                session_ttl_hours=8,
                base_url="http://localhost:8000",
                init_admin_password=None,
                invite_ttl_seconds=3600,
                magic_ttl_seconds=300,
            ),
        )
    else:
        auth = UnifiedAuthProvider(
            source="oidc",
            oidc_config=OIDCConfig(
                issuer="https://identity.example",
                client_id="route-inventory",
                client_secret="route-inventory",
                redirect_uri="http://localhost:8000/auth/callback",
                cookie_secret=b"route-inventory-key" * 2,
                scopes="openid email profile",
                session_ttl_hours=8,
                logout_redirect_uri=None,
                allowed_domains=None,
                provider_type="oidc",
                authorization_endpoint="https://identity.example/authorize",
                token_endpoint="https://identity.example/token",
                jwks_uri="https://identity.example/jwks",
                userinfo_endpoint=None,
                allow_invites=True,
            ),
        )
    # The real cipher is lazy; enumerating routes never calls its external KMS service.
    cipher = KmsSecretCipher("route-inventory")
    return create_app(
        plane=plane,
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=root / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        policy_store=SqlAlchemyPolicyStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        account_store=accounts,
        auth_provider=auth,
        feature_flags=FeatureFlags(enabled_features=frozenset(Feature)),
        inbox_item_store=SqlAlchemyInboxItemStore(db_uri),
        proactive_agent_settings_store=ProactiveAgentSettingsStore(db_uri),
        memory_store=SqlAlchemyMemoryStore(db_uri),
        space_store=LocalSpaceStore(str(root / "spaces")),
        preference_store=SqlAlchemyPreferenceStore(db_uri, authority_id="route-inventory"),
        mcp_registry=McpRegistry(McpRegistryConfig(services=[]), None),
        github_config=GitHubAppConfig(
            None, "client", "secret", None, "http://localhost/callback", None
        ),
        github_store=GithubConnectionStore(db_uri, cipher),
        databricks_config=DatabricksConfig(
            "client", "secret", "http://localhost/callback", "all-apis"
        ),
        databricks_store=DatabricksConnectionStore(db_uri, cipher),
    )


@pytest.mark.parametrize("source", ["accounts", "oidc"])
@pytest.mark.parametrize("web_ui", [False, True], ids=["api-only", "built-ui"])
def test_project_routes_across_optional_routers(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, web_ui: bool
) -> None:
    # Optional stores, auth alternatives and SPA mounts hide gaps from a default-app review.
    monkeypatch.setenv("OMNIGENT_DEVICE_GRANT_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_DEVICE_CLIENT_SECRET", "route-inventory")
    ui = tmp_path / "web-ui"
    if web_ui:
        ui.mkdir()
        (ui / "index.html").write_text("<!doctype html><title>Routes</title>")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", ui)
    app = _build_route_app(db_uri, tmp_path, source)
    try:
        recorded = record_route_planes(app.routes)
        # The inventory covers each route exactly once, cross-checked against
        # an independent walk: fastapi's own OpenAPI generation flattens the
        # include markers itself, so every (path, method) it reports must
        # appear in the inventory — and none may appear twice. Schema paths
        # use normalized templates, so read each entry's path_format.
        schema_pairs = {
            (path, method.upper())
            for path, operations in app.openapi()["paths"].items()
            for method in operations
        }
        inventory_pairs = [
            (getattr(entry.route, "path_format", None) or entry.path, method)
            for entry in recorded
            for method in entry.methods
            if "WEBSOCKET" not in entry.methods and "MOUNT" not in entry.methods
        ]
        assert set(inventory_pairs) >= schema_pairs
        assert len(inventory_pairs) == len(set(inventory_pairs))
        assert all(
            entry.methods and entry.target in ("session", "project", "shared")
            for entry in recorded
        )
        assert {entry.path for entry in recorded if entry.target == "project"} >= PROJECT_PATHS
        for factory_mcp_path in ("/v1/factory/mcp", "/v1/factory/mcp/pi-ask"):
            factory_mcp = next(entry for entry in recorded if entry.path == factory_mcp_path)
            assert factory_mcp.target == "project"
            assert route_identity(factory_mcp.route) not in PROJECT_SERVED_NOW
        served = {
            (method, entry.path): route_identity(entry.route)
            for entry in recorded
            if route_identity(entry.route) in PROJECT_SERVED_NOW
            for method in entry.methods
        }
        assert served == PROJECT_ROUTE_HANDLERS
        web_routes = Path(__file__).resolve().parents[2] / "web/src/lib/projectRoutes.json"
        assert sorted(json.loads(web_routes.read_text())) == sorted(map(list, served))
        assert {entry.path for entry in recorded if entry.target == "session"} >= SESSION_PATHS
        assert {
            route_identity(entry.route) for entry in recorded if entry.target == "project"
        } >= PROJECT_SERVED_NOW
        assert {
            route_identity(entry.route) for entry in recorded if entry.target == "shared"
        } == set(SHARED_ROUTES)
        assert any("WEBSOCKET" in entry.methods for entry in recorded)
        assert any("MOUNT" in entry.methods for entry in recorded) is web_ui

        # New routes use URL ownership even when the endpoint has no recorded identity.
        future_targets = {
            "/v1/projects/new-route": "project",
            "/v1/factory/new-route": "project",
            "/v1/projectsx/new-route": "session",
            "/v1/factoryx/new-route": "session",
            "/v1/new-route": "session",
            "/health/details": "session",
        }

        def future_route():
            return {"status": "ok"}

        for path in future_targets:
            app.add_api_route(path, future_route, methods=["GET"])
        assert {
            entry.path: entry.target
            for entry in record_route_planes(app.routes)
            if entry.path in future_targets
        } == future_targets
    finally:
        app.state.factory.close()


@pytest.mark.parametrize(
    "has_iter_route_contexts",
    [True, False],
    ids=["iter_route_contexts", "without_iter_route_contexts"],
)
def test_retain_routes_survives_the_marker_candidate_cache(
    monkeypatch: pytest.MonkeyPatch, has_iter_route_contexts: bool
) -> None:
    """Pruning must defeat fastapi's marker caches, not just edit route lists.

    fastapi 0.162 caches each include marker's flattened candidates keyed on a
    SUM of nested router versions (fastapi routing.py:1660-1683, 2645-2656).
    Editing the original routers in place can leave that sum unchanged while
    routes are gone — the version arithmetic of this exact shape: pruning the
    /secret route and the nested child bumps the parent's version by one while
    removing the child's contribution from the sum, netting zero. The marker
    then keeps dispatching its cached list, including the pruned routes.
    """
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from omnigent.planes.routes import retain_routes

    if not has_iter_route_contexts:
        # fastapi 0.137.0 and 0.137.1 add include markers but lack this helper.
        monkeypatch.delattr("fastapi.routing.iter_route_contexts", raising=False)

    nested = APIRouter()

    @nested.get("/nested")
    async def nested_endpoint() -> dict[str, bool]:
        return {"nested": True}

    parent = APIRouter()

    @parent.get("/secret")
    async def secret_endpoint() -> dict[str, bool]:
        return {"secret": True}

    @parent.get("/keep")
    async def keep_endpoint() -> dict[str, bool]:
        return {"kept": True}

    parent.include_router(nested)

    app = FastAPI()
    app.include_router(parent, prefix="/v1")
    # Populate the include marker's candidate caches, as any first request does.
    assert any(
        getattr(route, "path", None) == "/v1/secret" for route in iter_effective_routes(app.routes)
    )

    retain_routes(app.router.routes, lambda route: getattr(route, "name", "") == "keep_endpoint")

    client = TestClient(app)
    assert client.get("/v1/keep").status_code == 200
    assert client.get("/v1/secret").status_code == 404
    assert client.get("/v1/nested").status_code == 404

    # The original routers are untouched, so a later app in this process
    # (module-level DEBUG_ROUTERS, shared fixtures) still serves every route.
    later = FastAPI()
    later.include_router(parent, prefix="/v1")
    assert any(route.path == "/v1/secret" for route in iter_effective_routes(later.routes))
    assert TestClient(later).get("/v1/secret").status_code == 200
