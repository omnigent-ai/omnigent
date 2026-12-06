"""Guard route ownership across optional routers and auth modes a single app cannot expose."""

from pathlib import Path

import pytest

from omnigent.connections.databricks import DatabricksConnectionStore
from omnigent.connections.github import GithubConnectionStore
from omnigent.planes.routes import (
    PROJECT_SERVED_NOW,
    SHARED_ROUTES,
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

# Pin the project API surface independently of the classifier’s prefix rules.
PROJECT_PATHS = frozenset(
    {
        "/v1/factory/shared-projects",
        "/v1/factory/shared-with-me",
        "/v1/projects",
        "/v1/projects/order",
        "/v1/projects/{project_id}",
        "/v1/projects/{project_id}/agents",
        "/v1/projects/{project_id}/agents/fork",
        "/v1/projects/{project_id}/agents/{agent_id}/promote",
        "/v1/projects/{project_id}/board-reads/audit",
        "/v1/projects/{project_id}/board-reads/stages",
        "/v1/projects/{project_id}/board-reads/tickets",
        "/v1/projects/{project_id}/board-reads/tickets/{ticket_id}",
        "/v1/projects/{project_id}/board-reads/tickets/{ticket_id}/comments",
        "/v1/projects/{project_id}/factory",
        "/v1/projects/{project_id}/factory/beta/line-stats",
        "/v1/projects/{project_id}/factory/beta/merged-prs",
        "/v1/projects/{project_id}/factory/beta/merged-prs/refresh",
        "/v1/projects/{project_id}/factory/beta/spend",
        "/v1/projects/{project_id}/factory/mandate-proposals",
        "/v1/projects/{project_id}/factory/mandate-proposals/{proposal_id}/accept",
        "/v1/projects/{project_id}/factory/mandate-proposals/{proposal_id}/dismiss",
        "/v1/projects/{project_id}/factory/reviewer",
        "/v1/projects/{project_id}/factory/router",
        "/v1/projects/{project_id}/factory/settings",
        "/v1/projects/{project_id}/factory/shares",
        "/v1/projects/{project_id}/factory/shares/{user_id}",
        "/v1/projects/{project_id}/factory/stages",
        "/v1/projects/{project_id}/files",
        "/v1/projects/{project_id}/files/folders",
        "/v1/projects/{project_id}/files/{file_id}",
        "/v1/projects/{project_id}/files/{file_id}/comments",
        "/v1/projects/{project_id}/files/{file_id}/comments/{comment_id}",
        "/v1/projects/{project_id}/files/{file_id}/content",
        "/v1/projects/{project_id}/identities",
        "/v1/projects/{project_id}/identities/{identity_id}",
        "/v1/projects/{project_id}/identities/{identity_id}/restore",
        "/v1/projects/{project_id}/identities/{identity_id}/retire",
        "/v1/projects/{project_id}/identities/{identity_id}/session",
        "/v1/projects/{project_id}/kpis",
        "/v1/projects/{project_id}/kpis/revisions",
        "/v1/projects/{project_id}/memory/entries",
        "/v1/projects/{project_id}/memory/entry",
        "/v1/projects/{project_id}/memory/search",
        "/v1/projects/{project_id}/read-state",
        "/v1/projects/{project_id}/slack/audit",
        "/v1/projects/{project_id}/slack/links",
        "/v1/projects/{project_id}/slack/links/{binding_id}",
        "/v1/projects/{project_id}/slack/links/{binding_id}/manager",
        "/v1/projects/{project_id}/telemetry",
        "/v1/projects/{project_id}/tickets",
        "/v1/projects/{project_id}/tickets/counts",
        "/v1/projects/{project_id}/tickets/intake",
        "/v1/projects/{project_id}/tickets/intake/audit",
        "/v1/projects/{project_id}/tickets/lanes",
        "/v1/projects/{project_id}/tickets/search",
        "/v1/projects/{project_id}/tickets/summary",
        "/v1/projects/{project_id}/tickets/{ticket_id}",
        "/v1/projects/{project_id}/tickets/{ticket_id}/attachments",
        "/v1/projects/{project_id}/tickets/{ticket_id}/comments",
        "/v1/projects/{project_id}/tickets/{ticket_id}/events",
        "/v1/projects/{project_id}/tickets/{ticket_id}/pull-requests",
        "/v1/projects/{project_id}/tickets/{ticket_id}/pull-requests/status",
        "/v1/projects/{project_id}/tickets/{ticket_id}/related",
        "/v1/projects/{project_id}/tickets/{ticket_id}/seen",
        "/v1/projects/{project_id}/tickets/{ticket_id}/sessions",
        "/v1/projects/{project_id}/tickets/{ticket_id}/sessions/{session_id}",
        "/v1/projects/{project_id}/tickets:delete-all",
    }
)


def _build_route_app(db_uri: str, root: Path, source: str):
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
        assert [entry.route for entry in recorded] == app.routes
        assert all(
            entry.methods and entry.target in ("session", "project", "shared")
            for entry in recorded
        )
        assert {entry.path for entry in recorded if entry.target == "project"} == PROJECT_PATHS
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
