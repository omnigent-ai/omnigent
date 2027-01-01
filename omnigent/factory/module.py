"""Factory's HTTP routes, mounted on every server and refused with 404 while gated off.

Each route passes :func:`omnigent.factory.access.require_project` (or, for routes
without a project, :func:`omnigent.factory.access.available_factory`) as a dependency, so
the gate answers before the request body is read. The routes are kept out of the
public API reference while Factory is in beta.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    available_factory,
    factory_for,
    gated_project,
    not_found,
    require_project,
)
from omnigent.factory.config_template import (
    MAX_TEMPLATE_BYTES,
    ConfigTemplate,
    invalid,
    parse_template,
    template_yaml,
)
from omnigent.factory.helper_limit import MAX_CONCURRENT_HELPERS_SETTING, max_concurrent_helpers
from omnigent.factory.managed_tasks import RULE_PROVIDERS, SLACK
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    HOME_SPACE_SUGGESTION_DISMISSED_SETTING,
    HOME_SPACE_SUGGESTION_SETTING,
    FactorySettingsSnapshot,
    factory_turned_on,
    home_space_id_or_none,
)
from omnigent.factory.role_agents import mint_lead_agent
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SHARE_PAGE_MAX
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.factory.stage_edits import StageEdit, set_stages
from omnigent.factory.stages import (
    project_stages,
    review_stage,
    stage_settings_fingerprint,
)
from omnigent.factory.work_rules import (
    MAX_APPROVALS,
    OWNER_CONFIRMATION_KEY,
    WORK_RULES_MAX_KINDS,
    KindEdit,
    WorkRules,
    project_work_rules,
    reject_legacy_work_rules_edit,
    software_template,
    work_rules_fingerprint,
)
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, canonical_grantee_id
from omnigent.server.feature_flags import Feature
from omnigent.server.project_text_refresh import refresh_after_project_text_edit
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._session_create_validation import (
    validate_factory_project_runtime_config,
)
from omnigent.server.routes.projects import shared_project_response
from omnigent.server.session_sharing import is_reserved_grantee
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH
from omnigent.stores.project_store.sqlalchemy_store import project_entity

_logger = logging.getLogger(__name__)

#: Default page of ``GET /v1/factory/shared-projects``.
SHARED_PROJECTS_PAGE = 100
CONNECTION_TASK_PAGE = 100
SHARE_LEVELS = {"viewer": LEVEL_READ, "editor": LEVEL_EDIT, "manager": LEVEL_MANAGE}
SHARE_LEVEL_NAMES = {level: name for name, level in SHARE_LEVELS.items()}


class FactoryShareGrant(BaseModel):
    """The named access level to grant to a person."""

    model_config = ConfigDict(extra="forbid")

    level: str


class FactoryOptIn(BaseModel):
    """Turn Factory on or off for a project."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class FactorySettingsChange(BaseModel):
    """Settings to change; a key left out is kept and ``null`` removes it."""

    model_config = ConfigDict(extra="forbid")

    mandate: str | None = None
    board_readers: list[str] | None = Field(default=None, max_length=MAX_LEVELS_BATCH)
    review_stage: str | None = Field(default=None, max_length=64)
    home_space_id: str | None = Field(default=None, max_length=64)
    expected_home_space_id: str | None = Field(default=None, max_length=64)
    # Link only while no Home space is set. Older servers refuse the field, so they never link.
    require_no_home_space: StrictBool | None = None
    # Only true is accepted; the settings store refuses false and null.
    home_space_suggestion_dismissed: StrictBool | None = None
    work_rules: WorkRules | KindEdit | None = None
    # The settings store checks its range.
    max_concurrent_helpers: StrictInt | None = None

    @field_validator("work_rules", mode="before")
    @classmethod
    def _current_rules_editor(cls, value: object) -> object:
        # Deprecated format-2 editor reload response; remove in 0.30.0.
        reject_legacy_work_rules_edit(value)
        return value


def settings_view(
    snapshot: FactorySettingsSnapshot,
    caller: FactoryCaller,
    filter_groups: Callable[[], Sequence[str]],
    *,
    beta_available: bool,
    owner_handoffs_available: bool,
) -> dict[str, Any]:
    """A project's Factory settings as *caller* sees them; only its owner sees the
    owner-only board readers. *filter_groups* names the ticket filters this database
    compares exactly."""
    settings = snapshot.settings
    mandate = settings.get("mandate")
    stages = project_stages(settings)
    reviewed = review_stage(settings, stages)
    rules = project_work_rules(settings)
    view: dict[str, Any] = {
        "project_id": snapshot.project_id,
        "enabled": factory_turned_on(snapshot),
        "beta_available": factory_turned_on(snapshot) and beta_available,
        "ticket_owner_handoffs": factory_turned_on(snapshot) and owner_handoffs_available,
        "mandate": mandate if isinstance(mandate, str) else "",
        "stages": stages.view(),
        "stage_settings_fingerprint": stage_settings_fingerprint(stages),
        "review_stage": reviewed.id if reviewed is not None else None,
        "work_rules": rules.api_document(),
        "permission_level": caller.level,
        # This server filters tickets; ticket_filter_groups names the fields it compares
        # exactly here, which leaves out owner on MySQL until that column is exact.
        "ticket_filters": True,
        "ticket_action_filters": {"needs": ["you", "input"], "unknown_counts": True},
        "ticket_filter_groups": list(filter_groups()),
    }
    if caller.is_owner and isinstance(rules, WorkRules):
        view["approval_limits"] = {
            "ordinary": MAX_APPROVALS,
            "confirmation_id": OWNER_CONFIRMATION_KEY,
            # Deprecated response alias; remove in 0.30.0.
            "confirmation_key": OWNER_CONFIRMATION_KEY,
        }
        view["software_template"] = software_template(settings).api_document()
    if error := rules.error:
        view["work_rules_error"] = error
    if caller.is_owner or caller.level >= LEVEL_MANAGE:
        view["kind_limit_reached"] = len(rules.kinds) >= WORK_RULES_MAX_KINDS
        view["kind_slots_available"] = WORK_RULES_MAX_KINDS - len(rules.kinds)
        view["work_rules_fingerprint"] = work_rules_fingerprint(settings)
    if caller.is_owner:
        view["board_readers"] = list(settings.get("board_readers") or [])
        home_space_id = settings.get(HOME_SPACE_SETTING)
        view["home_space_id"] = home_space_id if isinstance(home_space_id, str) else None
        view[HOME_SPACE_SUGGESTION_SETTING] = home_space_id_or_none(
            settings.get(HOME_SPACE_SUGGESTION_SETTING)
        )
        view[HOME_SPACE_SUGGESTION_DISMISSED_SETTING] = (
            settings.get(HOME_SPACE_SUGGESTION_DISMISSED_SETTING) is True
        )
    # Read only for an opted-in project, so a project with Factory off shows no limit.
    if factory_turned_on(snapshot):
        view[MAX_CONCURRENT_HELPERS_SETTING] = max_concurrent_helpers(settings)
    return view


def _connection_rows(
    factory: FactoryRuntime, project: Project
) -> dict[str, tuple[list[str], bool]]:
    """Each provider's connections as their desired states, and whether more went unread.

    One capped read gives every readable rule, as the provider pages list them; a project
    over the cap counts no rules.
    """
    from omnigent.factory.beta.connection_rules import RULE_CAP, ConnectionRuleStore
    from omnigent.factory.beta.slack_link import list_links
    from omnigent.factory.beta.store import BetaStoreError

    try:
        rules = ConnectionRuleStore(factory.beta).list_by_project(project.id, limit=RULE_CAP).items
    except BetaStoreError:
        rules = None
    rows: dict[str, tuple[list[str], bool]] = {
        provider: (
            [rule.desired_state for rule in rules or () if rule.provider == provider],
            rules is None,
        )
        for provider in RULE_PROVIDERS
    }
    # Only each link's desired state is read, which doesn't depend on the team.
    links = list_links(factory, project.id, team=None, limit=CONNECTION_TASK_PAGE)
    rows[SLACK.source] = (
        [link["desired_state"] for link in links.items],
        links.next_cursor is not None,
    )
    return rows


def _settings_response(
    factory: FactoryRuntime, project: Project, caller: FactoryCaller, app_state: Any
) -> dict[str, Any]:
    """The settings response for *project*. Opening its seal may call the key service,
    so routes run this in a thread rather than on the event loop."""
    from omnigent.factory.beta.slack_link import new_link_allowed
    from omnigent.factory.team import factory_team

    view = settings_view(
        factory.settings.snapshot(project),
        caller,
        factory.tickets.filter_groups,
        beta_available=factory.beta_ready(),
        owner_handoffs_available=factory.owner_handoffs_enabled(),
    )
    # Whether a new Slack link on the project passes its team or sharing-pilot check, and
    # whether this person has the creator's controls.
    view["slack_connection_available"] = view["creator_controls"] = False
    if view["beta_available"]:
        try:
            team = factory_team(factory, project)
        except Exception:
            # Settings still load; a link attempt reports the failure itself.
            _logger.warning("Couldn't read project %s's Factory team", project.id, exc_info=True)
        else:
            view["slack_connection_available"] = new_link_allowed(
                app_state, project.user_id, team=team
            )
            view["creator_controls"] = caller.source_session_id is None and (
                caller.has_creator_controls(team)
            )
    if caller.is_owner:
        view["approval_delegation"] = factory.uses_sql_sharing()
        view["approval_label_filters"] = True
    return view


def gate(
    access: FactoryAccess,
    *,
    min_level: int = LEVEL_READ,
    human_only: bool = False,
    owner_only: bool = False,
    active: bool = True,
) -> Callable[[Request, str], Awaitable[FactoryCaller]]:
    """A route dependency that passes the Factory gate for the path's ``project_id``."""

    async def caller(request: Request, project_id: str) -> FactoryCaller:
        return await require_project(
            request,
            project_id,
            access,
            min_level=min_level,
            human_only=human_only,
            owner_only=owner_only,
            active=active,
        )

    return caller


def create_factory_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    person = Annotated[FactoryCaller, Depends(gate(access, human_only=True))]
    owner = Annotated[
        FactoryCaller, Depends(gate(access, owner_only=True, human_only=True, active=False))
    ]
    editor = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT))]
    manager = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE, human_only=True))
    ]

    @router.get("/projects/{project_id}/factory")
    async def get_factory_settings(
        request: Request, response: Response, caller: reader
    ) -> dict[str, Any]:
        """The project's Factory settings with a work rules ETag for kind editors."""
        factory = factory_for(request, caller.project.user_id)
        settings = await asyncio.to_thread(
            _settings_response, factory, caller.project, caller, request.app.state
        )
        if fingerprint := settings.get("work_rules_fingerprint"):
            response.headers["ETag"] = f'"{fingerprint}"'
            response.headers["Cache-Control"] = "no-store"
            response.headers["Access-Control-Expose-Headers"] = "ETag"
        return settings

    async def template_owner(request: Request, project_id: str) -> FactoryCaller:
        if not request.app.state.feature_flags.enabled(Feature.FACTORY_CONFIG_TEMPLATES):
            raise not_found()
        return await require_project(request, project_id, access, owner_only=True, human_only=True)

    template_caller = Annotated[FactoryCaller, Depends(template_owner)]

    @router.get("/projects/{project_id}/factory/template")
    async def export_template(
        request: Request, response: Response, caller: template_caller
    ) -> Any:
        factory = factory_for(request, caller.project.user_id)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Accept"
        document = await asyncio.to_thread(
            factory.settings.read_config_template, caller.project.id, caller.user_id
        )
        if request.headers.get("accept") == "application/yaml":
            return Response(
                await asyncio.to_thread(template_yaml, document),
                media_type="application/yaml",
                headers={
                    "Cache-Control": "no-store",
                    "Vary": "Accept",
                    "Content-Disposition": 'attachment; filename="factory-template.yaml"',
                },
            )
        return document

    async def template_body(request: Request) -> ConfigTemplate:
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_TEMPLATE_BYTES:
                raise invalid("Template exceeds 512 KiB.")
            data.extend(chunk)
        return await asyncio.to_thread(parse_template, bytes(data))

    @router.post("/projects/{project_id}/factory/template/preview")
    async def preview_template(request: Request, caller: template_caller) -> dict[str, Any]:
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(
            factory.settings.read_config_template,
            caller.project.id,
            caller.user_id,
            await template_body(request),
        )

    @router.put("/projects/{project_id}/factory/template")
    async def import_template(request: Request, caller: template_caller) -> dict[str, Any]:
        factory = factory_for(request, caller.project.user_id)
        revision = request.headers.get("if-match")
        if not revision:
            raise invalid("Preview the template before importing.")
        preview, updated = await asyncio.to_thread(
            factory.settings.import_config_template,
            caller.project.id,
            caller.user_id,
            await template_body(request),
            revision,
        )
        if updated is not None:
            refresh_after_project_text_edit(request.app, updated)
        return preview

    @router.get("/projects/{project_id}/factory/connections")
    async def get_project_connections(request: Request, caller: reader) -> dict[str, Any]:
        """Sanitized connection counts for anyone who can read the project."""
        factory = factory_for(request, caller.project.user_id)
        rows = (
            await asyncio.to_thread(_connection_rows, factory, caller.project)
            if factory.beta_ready()
            else {}
        )
        slack_states, slack_more = rows.pop(SLACK.source, ([], False))
        rules_more = any(more for _, more in rows.values())
        return {
            "object": "project.connections",
            "configured_count": sum(len(states) for states, _ in rows.values())
            + len(slack_states),
            "configured_count_more": rules_more or slack_more,
            "source_scan_complete": not rules_more,
            "sources": [
                {
                    "provider": provider,
                    "automation_count": len(states),
                    "states": sorted(set(states)),
                }
                for provider, (states, _) in rows.items()
                if states
            ],
            "slack_count": len(slack_states),
            "slack_count_more": slack_more,
        }

    @router.put("/projects/{project_id}/factory")
    async def set_factory(request: Request, body: FactoryOptIn, caller: owner) -> dict[str, Any]:
        """Turn Factory on or off for the project; the owner only, in person.

        Turning it on creates the project's Lead. Turning it off keeps the data.
        """
        factory = factory_for(request, caller.project.user_id)
        had_lead = body.enabled and await asyncio.to_thread(
            factory.settings.lead_exists, caller.project.id
        )
        if body.enabled:
            await validate_factory_project_runtime_config(
                caller.project.config,
                user_id=caller.user_id,
                host_store=getattr(request.app.state, "host_store", None),
            )

        def update() -> Project | None:
            updated = factory.settings.update(
                caller.project.id,
                actor_user_id=caller.user_id,
                changes={"enabled": body.enabled},
                expected_config=caller.project.config if body.enabled else None,
            )
            if updated is not None:
                # Open panels recheck access once: turning Factory off removes their
                # tickets. In the same joined worker as the commit, so a cancelled request
                # still sends it.
                factory.ticket_activity_hinted(updated.id)
            return updated

        project = await to_thread_joined(update)
        if project is None:
            raise not_found()
        if body.enabled and not had_lead:
            # The Lead is a role like the rest, so a fresh one gets its own agent.
            await asyncio.to_thread(mint_lead_agent, factory, project, caller.user_id)
        return await asyncio.to_thread(
            _settings_response, factory, project, caller, request.app.state
        )

    @router.patch("/projects/{project_id}/factory/settings")
    async def update_factory_settings(
        request: Request, body: FactorySettingsChange, caller: person
    ) -> dict[str, Any]:
        """Managers may edit kinds, the mandate and helper limit. Approval edits are owner-only."""
        changes = body.model_dump(exclude_unset=True)
        require_no_home_space = changes.pop("require_no_home_space", None) is True
        expected_home_space_id = changes.pop("expected_home_space_id", None)
        if isinstance(body.work_rules, KindEdit):
            changes["work_rules"] = body.work_rules
        factory = factory_for(request, caller.project.user_id)
        if not changes and expected_home_space_id is None and not require_no_home_space:
            return await asyncio.to_thread(
                _settings_response, factory, caller.project, caller, request.app.state
            )

        def check_settings_access(project: Project, session: Session) -> None:
            if (
                "work_rules" in changes
                and not caller.is_owner
                and factory.project_level(project, caller.user_id, session=session) != LEVEL_MANAGE
            ):
                raise OmnigentError(
                    "Manager access required to edit kinds", code=ErrorCode.FORBIDDEN
                )
            proposed = body.board_readers
            if proposed:
                readers = list(
                    session.scalars(
                        select(SqlProject).where(
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.id.in_(proposed),
                        )
                    )
                )
                if len(readers) != len(proposed):
                    raise not_found()
                for row in readers:
                    reader = project_entity(row)
                    if reader.user_id != caller.user_id:
                        gated_project(factory, reader.id, project=reader)
                    if (
                        factory.project_level(reader, caller.user_id, session=session) or 0
                    ) < LEVEL_READ:
                        raise not_found()

        project = await asyncio.to_thread(
            factory.settings.update,
            caller.project.id,
            actor_user_id=caller.user_id,
            actor_level=caller.level,
            changes=changes,
            expected_config=request.headers.get("if-match"),
            expected_home_space_id=expected_home_space_id,
            require_no_home_space=require_no_home_space,
            authorize=check_settings_access,
        )
        if project is None:
            raise not_found()
        if "mandate" in changes:
            refresh_after_project_text_edit(request.app, project)
        return await asyncio.to_thread(
            _settings_response, factory, project, caller, request.app.state
        )

    @router.put("/projects/{project_id}/factory/stages")
    async def edit_stages(
        request: Request, body: StageEdit, caller: editor, background: BackgroundTasks
    ) -> dict[str, Any]:
        """Replace the project's stages, moving removed stages' tickets (Editor or more).

        End stages change only in an edit that sends ``outcome``, as
        :func:`~omnigent.factory.stages.stage_change` describes.
        """
        # Run the edit as a ticket write, so the moved tickets' ``updated`` events are
        # pushed after the response like any other ticket write's, not left for the outbox.
        # They are push-only: an edit can move hundreds of tickets, and before this a stage
        # move never reached ticket listeners or automation matching, so it still doesn't.
        # Imported here: ticket_routes imports this module's gate.
        from omnigent.factory.ticket_routes import run_write

        return await run_write(background, request, caller, set_stages, body)

    @router.put("/projects/{project_id}/factory/shares/{user_id}")
    async def grant_share(
        request: Request, user_id: str, body: FactoryShareGrant, caller: manager
    ) -> dict[str, Any]:
        """Grant Viewer, Editor or Manager access.

        Only the owner or a Manager can do this, in person.
        """
        level = SHARE_LEVELS.get(body.level)
        if level is None:
            raise OmnigentError("Unknown project share level", code=ErrorCode.INVALID_INPUT)
        grantee = canonical_grantee_id(access.auth_provider, user_id)
        if is_reserved_grantee(grantee):
            raise OmnigentError("Name a person to share with", code=ErrorCode.INVALID_INPUT)
        factory = factory_for(request, caller.project.user_id)
        if caller.user_id is None:
            raise OmnigentError("Sharing needs a signed-in user", code=ErrorCode.FORBIDDEN)
        await asyncio.to_thread(
            factory.grant_project, caller.project, grantee, level, actor=caller.user_id
        )
        return {
            "user_id": grantee,
            "level": body.level,
            "factory_enabled": await asyncio.to_thread(factory.enabled_for, grantee),
        }

    @router.get("/projects/{project_id}/factory/shares")
    async def list_shares(
        request: Request,
        caller: manager,
        after: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=SHARE_PAGE_MAX, ge=1, le=SHARE_PAGE_MAX),
    ) -> dict[str, Any]:
        """Return one page of the project's stored shares.

        The owner's access comes from owning the project, so it isn't listed.
        """
        factory = factory_for(request, caller.project.user_id)

        def listing() -> dict[str, Any]:
            page = factory.project_grants(caller.project, after=after, limit=limit)
            provider = request.app.state.project_access_provider
            # Unwrapped providers retain the existing three-level offering.
            levels = (
                provider.grantable_levels(caller.project, actor=caller.user_id)
                if isinstance(provider, SharingPolicyProvider)
                else SHARE_LEVEL_NAMES
            )
            return {
                "object": "list",
                "grantable_levels": [SHARE_LEVEL_NAMES[level] for level in levels],
                "data": [
                    {
                        "user_id": grant.user_id,
                        "level": SHARE_LEVEL_NAMES[grant.level],
                        "granted_by": grant.granted_by,
                        "factory_enabled": factory.enabled_for(grant.user_id),
                    }
                    for grant in page.items
                    if grant.user_id != caller.project.user_id and grant.level in SHARE_LEVEL_NAMES
                ],
                "next_cursor": page.next_cursor,
            }

        return await asyncio.to_thread(listing)

    @router.delete("/projects/{project_id}/factory/shares/{user_id}", status_code=204)
    async def revoke_share(request: Request, user_id: str, caller: manager) -> None:
        """Revoke a share. Only the owner or a Manager can do this, in person."""
        factory = factory_for(request, caller.project.user_id)
        if caller.user_id is None:
            raise OmnigentError("Sharing needs a signed-in user", code=ErrorCode.FORBIDDEN)
        await asyncio.to_thread(
            factory.revoke_project,
            caller.project,
            canonical_grantee_id(access.auth_provider, user_id),
            actor=caller.user_id,
        )

    @router.get("/factory/shared-with-me")
    @router.get("/factory/shared-projects")
    async def list_shared_projects(
        request: Request,
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=SHARED_PROJECTS_PAGE, ge=1, le=MAX_LEVELS_BATCH),
    ) -> dict[str, Any]:
        """Factory projects others share with the caller, one page at a time."""
        user_id = require_user(request, access.auth_provider)
        factory = available_factory(request)
        shared, cursor = await asyncio.to_thread(
            factory.shared_projects_page, user_id, after=after, limit=limit
        )
        return {
            "object": "list",
            "data": [shared_project_response(project, level) for project, level in shared],
            "next_cursor": cursor,
        }

    return router


def register(app: FastAPI, access: FactoryAccess) -> None:
    """Mount Factory's routes on *app*; each refuses with 404 while Factory is gated off."""
    # Route modules build on this one's gate, so they're imported once it's defined.
    from omnigent.factory.board_read_routes import create_board_read_router
    from omnigent.factory.file_routes import create_file_router
    from omnigent.factory.identity_placement import create_identity_placement_router
    from omnigent.factory.identity_routes import create_identity_router
    from omnigent.factory.identity_sessions import create_identity_session_router
    from omnigent.factory.intake_routes import create_intake_router
    from omnigent.factory.project_agents import create_project_agent_router
    from omnigent.factory.session_defaults import create_session_defaults_router
    from omnigent.factory.ticket_routes import create_ticket_router
    from omnigent.factory.ticket_updates import create_updates_router, install_settings_dispatch

    if app.state.factory is not None:
        # The process's one settings listener, registered once here rather than per socket.
        install_settings_dispatch(app.state)
    if app.state.factory is not None and app.state.factory.may_be_enabled():
        app.include_router(create_updates_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_factory_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_session_defaults_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_identity_placement_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_board_read_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_intake_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_identity_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_identity_session_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_ticket_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_project_agent_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_file_router(access), prefix="/v1", tags=["factory"])
