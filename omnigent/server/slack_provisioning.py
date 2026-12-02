"""Provision the Slack watcher automation for a project's channel link.

The watcher runs as a scheduled task on a managed Omnigent server's
scheduled-task API (``POST {automation_url}/v1/scheduled-tasks``), usually in
another workspace, owned by the project owner. This server creates, updates, pauses and
deletes it, so people manage everything from Project settings and never edit the
automation. The calls go through the project Lead's host, signed there with the
owner's own Databricks login (see :mod:`omnigent.host.automation_requests`), so
the server holds no credential for that workspace. When the Lead's host isn't
connected, the owner's server-side Databricks connection is used if it is for
that workspace.

The watcher and its thread workers call this server's relay with the owner's own
Databricks login, so the automation's instructions carry no secret. Each link
names its automation API URL in Project settings;
the relay URL is the address the owner saved the link from, so no server
configuration is needed. The app's environment can set defaults (see
:meth:`SlackAutomationConfig.from_env`).
A link with no automation URL stays ``claimed`` and nothing is provisioned.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import httpx

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.models.model_fallbacks import SLACK_WATCHER_MODELS
from omnigent.server.slack_watcher_prompt import DEFAULT_WORKER_MODEL, watcher_prompt
from omnigent.stores.project_store.access import same_user_id

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.stores.project_slack_store import ProjectSlackStore, SlackBinding

_logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 30.0
_ACTIVE = "active"
_PAUSED = "paused"
# Marks automations this server manages, so overlap checks can tell them apart.
AUTOMATION_NAME_PREFIX = "[omnigent-slack]"
# The managed server's packaged agent the watcher runs as, unless a link names another.
DEFAULT_AGENT = "claude-native-ui"
DEFAULT_MANAGER_MODEL = SLACK_WATCHER_MODELS.model_ids[0]
# Runs in a fresh server-provisioned sandbox, not on any person's host.
EXECUTION_TARGET = "managed_sandbox"
# Every run continues one session, which the managed API allows every ten minutes.
SESSION_MODE = "continue"
DEFAULT_RRULE = "FREQ=MINUTELY;INTERVAL=10"
# No MCP selection by default: the automation worker's own Slack configuration is used.
DEFAULT_MCP_SERVICES: tuple[str, ...] = ()
# Reasons in a 401/403 that mean the owner must sign in again, not a setup problem.
_LOGIN_PROBLEM = re.compile(
    r"expired|sign(?:ed)? ?in|log ?in|unauthenticated|invalid (?:token|credential)",
    re.IGNORECASE,
)
_AGENT_ID = re.compile(r"^[0-9a-f]{32}$")
_CRON_MINUTES = re.compile(r"^\*/([0-9]{1,2}) \* \* \* \*$")


def _host(url: str) -> str:
    return (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower()


def schedule_rrule(schedule: str) -> str:
    """An RRULE for *schedule*, which may also be a ``*/N * * * *`` cron expression."""
    schedule = schedule.strip()
    if match := _CRON_MINUTES.match(schedule):
        return f"FREQ=MINUTELY;INTERVAL={int(match.group(1))}"
    return schedule.upper().removeprefix("RRULE:") or DEFAULT_RRULE


def agent_id_for(agent: str) -> str:
    """The managed server's id for *agent*: an id as given, or a packaged agent's name."""
    from omnigent.db.utils import builtin_agent_id

    agent = agent.strip()
    return agent if _AGENT_ID.match(agent) else builtin_agent_id(agent or DEFAULT_AGENT)


@dataclass(frozen=True)
class SlackAutomationConfig:
    """Defaults for where watcher automations run and how they call back.

    A link's own ``automation_url``, ``agent``, ``model`` and ``mcp_services``
    take precedence; ``relay_url`` here overrides the address a link was saved from.

    :param api_url: Base URL of the managed Omnigent API, e.g.
        ``https://automation.example.com/api/2.0/omnigent``, or ``""`` for none.
    :param relay_url: This server's public URL, which the watcher calls, or ``""``.
    :param agent: The agent the watcher runs as: a packaged agent's name or an id.
    :param model: Main automation session model; defaults to Sonnet.
    :param worker_model: Per-thread worker model; defaults to Opus.
    :param rrule: How often the watcher polls the channel.
    :param mcp_services: MCP services the watcher's sandbox starts with.
    :param factory_workspace_host: The factory app's workspace, supplied by its runtime.
    :param bot_team_id: Slack workspace of the deployment's verified bot, or ``""``.
    :param bot_user_id: The verified bot's Slack user ID, saved on each new link so the
        watcher skips bot discovery, or ``""``.
    """

    api_url: str = ""
    relay_url: str = ""
    agent: str = DEFAULT_AGENT
    model: str = DEFAULT_MANAGER_MODEL
    worker_model: str = DEFAULT_WORKER_MODEL
    rrule: str = DEFAULT_RRULE
    mcp_services: tuple[str, ...] = DEFAULT_MCP_SERVICES
    factory_workspace_host: str = ""
    bot_team_id: str = ""
    bot_user_id: str = ""

    def check_bot_identity(self, binding: SlackBinding) -> None:
        """Refuse a configured bot identity that is partial or conflicts with the link.

        :raises AutomationError: invalid configuration, or a different team or pinned bot.
        """
        if not self.bot_team_id and not self.bot_user_id:
            return
        from omnigent.stores.project_slack_store import TEAM_ID, USER_ID

        if not TEAM_ID.fullmatch(self.bot_team_id) or not USER_ID.fullmatch(self.bot_user_id):
            raise AutomationError("Configure both a valid Slack bot team ID and bot user ID")
        if binding.slack_team_id and binding.slack_team_id != self.bot_team_id:
            raise AutomationError("The channel's Slack workspace differs from the configured bot")
        if binding.bot_user_id and binding.bot_user_id != self.bot_user_id:
            raise AutomationError("The channel's pinned bot differs from the configured bot")

    def api_url_for(self, binding: SlackBinding) -> str:
        return ((binding.destination or {}).get("automation_url") or self.api_url).rstrip("/")

    def automation_link(self, binding: SlackBinding) -> str | None:
        """The watcher's page in the managed server's web UI, e.g. ``…/omnigent/tasks/<id>``."""
        if not binding.automation_id:
            return None
        parts = urlsplit(self.api_url_for(binding))
        if parts.scheme != "https" or not parts.path.startswith("/api/2.0/"):
            return None
        ui = parts.path.removeprefix("/api/2.0")
        return f"https://{parts.netloc}{ui}/tasks/{_task_id(binding.automation_id)}"

    def relay_url_for(self, binding: SlackBinding) -> str:
        return (self.relay_url or (binding.destination or {}).get("relay_url") or "").rstrip("/")

    @classmethod
    def from_env(cls) -> SlackAutomationConfig:
        """Read app defaults, including its platform-provided workspace host."""
        from omnigent.server.databricks_app import normalize_workspace_host

        relay_url = os.environ.get("OMNIGENT_SLACK_RELAY_URL", "").strip().rstrip("/")
        if not relay_url:
            domain = os.environ.get("OMNIGENT_DOMAIN", "").strip()
            relay_url = f"https://{domain}" if domain else ""
        if not relay_url:
            # A Databricks App's own public URL, set by the platform.
            app_url = os.environ.get("DATABRICKS_APP_URL", "").strip().rstrip("/")
            if app_url and "://" not in app_url:
                app_url = f"https://{app_url}"
            relay_url = app_url
        services = os.environ.get("OMNIGENT_SLACK_AUTOMATION_MCP_SERVICES")
        return cls(
            api_url=os.environ.get("OMNIGENT_SLACK_AUTOMATION_API_URL", "").strip().rstrip("/")
            or HACK_DEFAULT_AUTOMATION_API_URL,
            relay_url=relay_url,
            agent=os.environ.get("OMNIGENT_SLACK_AUTOMATION_AGENT", "").strip() or DEFAULT_AGENT,
            model=os.environ.get("OMNIGENT_SLACK_AUTOMATION_MODEL", "").strip()
            or DEFAULT_MANAGER_MODEL,
            worker_model=os.environ.get("OMNIGENT_SLACK_AUTOMATION_WORKER_MODEL", "").strip()
            or DEFAULT_WORKER_MODEL,
            rrule=schedule_rrule(os.environ.get("OMNIGENT_SLACK_AUTOMATION_SCHEDULE", "")),
            mcp_services=(
                tuple(name.strip() for name in services.split(",") if name.strip())
                if services is not None
                else DEFAULT_MCP_SERVICES
            ),
            factory_workspace_host=normalize_workspace_host(os.environ.get("DATABRICKS_HOST", ""))
            or "",
            bot_team_id=os.environ.get("OMNIGENT_SLACK_BOT_TEAM_ID", "").strip(),
            bot_user_id=os.environ.get("OMNIGENT_SLACK_BOT_USER_ID", "").strip(),
        )


# HACK: this branch's shared deployment, hard-coded so its Slack links work without deploy
# config. The reference policy rejects it on any pull request; remove before merging to main.
HACK_DEFAULT_AUTOMATION_API_URL = "https://dbc-a5d4177a-49dc.cloud.databricks.com/api/2.0/omnigent"

#: Shown on a link while the app has no automation service; names the exact setting.
MISSING_AUTOMATION_URL = (
    "This app has no automation service set up for Slack channels. Whoever deploys it needs "
    "to set the app's OMNIGENT_SLACK_AUTOMATION_API_URL environment variable to the managed "
    "Omnigent API, like https://<workspace>/api/2.0/omnigent (deploy/databricks/deploy.py "
    "takes --slack-automation-api-url), redeploy, then click Retry"
)


class AutomationAuthError(Exception):
    """The owner's connection was refused; they need to reconnect."""


# Why a link set up by a previous owner does nothing until the new owner links it again.
PREVIOUS_OWNER_LINK = (
    "This Slack link was set up by the project's previous owner. Unlink it, then link the "
    "channel again with your own sign-in."
)


class AutomationError(Exception):
    """The automation service refused or failed a request."""


# How long the Lead's host may take to sign and make one call.
_HOST_CALL_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class ViaHost:
    """Make a call on the owner's connected host, signed with the owner's login there."""

    registry: Any
    connection: Any

    async def send(self, method: str, url: str, body: dict[str, Any] | None) -> tuple[int, str]:
        from omnigent.host.frames import HostAutomationRequestFrame, encode_host_frame

        request_id = secrets.token_hex(8)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.connection.pending_automation_requests[request_id] = future
        frame = HostAutomationRequestFrame(
            request_id=request_id, method=method, url=url, body=body
        )
        try:
            try:
                self.registry.send_text(self.connection, encode_host_frame(frame))
            except ConnectionError as exc:
                raise AutomationError("The project Lead's host went offline; retry") from exc
            try:
                result = await asyncio.wait_for(future, timeout=_HOST_CALL_TIMEOUT_S)
            except TimeoutError as exc:
                raise AutomationError(
                    "The project Lead's host didn't answer in time; retry"
                ) from exc
        finally:
            self.connection.pending_automation_requests.pop(request_id, None)
        if result.get("error"):
            error = str(result["error"])
            if "login" in error.lower():
                raise AutomationAuthError(error)
            raise AutomationError(f"The project Lead's host refused the call: {error}")
        return int(result.get("status_code") or 0), str(result.get("body") or "")


class AutomationNotFoundError(AutomationError):
    """The automation is gone, for example deleted by hand."""


def _error_detail(text: str) -> str:
    """The managed API's reason for refusing a call, e.g. a validation message."""
    try:
        payload = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(payload, dict):
        detail = payload.get("detail", payload.get("error", payload))
        if isinstance(detail, dict):
            detail = detail.get("message") or detail
        if isinstance(detail, list):
            detail = "; ".join(
                f"{'.'.join(str(p) for p in item.get('loc', [])[1:])}: {item.get('msg')}"
                if isinstance(item, dict)
                else str(item)
                for item in detail
            )
        return str(detail)[:300]
    return text[:300]


class AutomationClient:
    """The managed Omnigent scheduled-task API, as the bearer's owner.

    Only five calls are made, all on ``{api_url}/v1/scheduled-tasks``: create,
    list, update (including pause and resume), and delete.
    """

    def __init__(self, api_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base = f"{api_url.rstrip('/')}/v1/scheduled-tasks"
        self._transport = transport

    async def _call(
        self,
        method: str,
        path: str,
        token: str | ViaHost,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One call, made directly with a bearer *token* or on the owner's host."""
        url = f"{self._base}{path}"
        if isinstance(token, ViaHost):
            status, text = await token.send(method, url, body)
        else:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_S, transport=self._transport
            ) as http:
                try:
                    response = await http.request(
                        method, url, json=body, headers={"Authorization": f"Bearer {token}"}
                    )
                except httpx.HTTPError as exc:
                    raise AutomationError(f"The automation service is unreachable: {exc}") from exc
            status, text = response.status_code, response.text
        if status == 401 or (status == 403 and _LOGIN_PROBLEM.search(_error_detail(text))):
            raise AutomationAuthError(
                f"The automation service refused the owner's login ({status}): "
                f"{_error_detail(text)}. Sign in again, then retry"
            )
        if status == 403:
            raise AutomationError(
                f"The automation service can't set up the watcher (403): {_error_detail(text)}. "
                "This is a setup or permission problem on that service, not an expired login"
            )
        if status == 404:
            if method == "DELETE":
                return {}
            raise AutomationNotFoundError("The automation no longer exists")
        if status >= 400:
            raise AutomationError(
                f"The automation service refused the watcher ({status}): {_error_detail(text)}"
            )
        try:
            return json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise AutomationError("The automation service returned a non-JSON answer") from exc

    async def create(self, token: str | ViaHost, task: dict[str, Any]) -> dict[str, Any]:
        return await self._call("POST", "", token, task)

    async def update(
        self, token: str | ViaHost, task_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._call("PATCH", f"/{task_id}", token, fields)

    async def set_state(self, token: str | ViaHost, task_id: str, state: str) -> dict[str, Any]:
        return await self.update(token, task_id, {"state": state})

    async def delete(self, token: str | ViaHost, task_id: str) -> None:
        await self._call("DELETE", f"/{task_id}", token)

    async def list(self, token: str | ViaHost) -> list[dict[str, Any]]:
        page = await self._call("GET", "", token)
        return list(page.get("scheduled_tasks") or [])

    async def share(self, token: str | ViaHost, task_id: str, user_id: str) -> str:
        """Give *user_id* Read on the task, the only level an automation can be shared at.

        :returns: The grantee ID as the managed server stores it, which may be spelled
            differently, e.g. lowercased.
        """
        grant = await self._call(
            "PUT", f"/{task_id}/permissions", token, {"user_id": user_id, "level": 1}
        )
        return str(grant.get("user_id") or user_id)

    async def unshare(self, token: str | ViaHost, task_id: str, user_id: str) -> None:
        if user_id in ("", ".", ".."):
            # These would resolve to the task itself and delete it.
            raise AutomationError(f"Refusing to unshare the automation from {user_id!r}")
        await self._call("DELETE", f"/{task_id}/permissions/{quote(user_id, safe='@')}", token)

    async def grants(self, token: str | ViaHost, task_id: str) -> tuple[set[str], bool]:
        """Who the task is shared with, from at most ``_GRANT_PAGES_MAX`` pages.

        :returns: The grantees read, and whether that's all of them. Its owner holds
            no grant and isn't listed.
        """
        people: set[str] = set()
        after = ""
        for _ in range(_GRANT_PAGES_MAX):
            query = f"?limit=1000&after={quote(after, safe='@')}" if after else "?limit=1000"
            page = await self._call("GET", f"/{task_id}/permissions{query}", token)
            people.update(str(grant["user_id"]) for grant in page.get("permissions") or [])
            after = str(page.get("next_cursor") or "")
            if not after:
                return people, True
        return people, False


# How long to wait before retrying a sharing sync that failed, per attempt.
_SHARING_RETRY_S = (60.0, 600.0, 3600.0)
# Bounds on one sharing pass: grant pages read, changes made, failures audited.
_GRANT_PAGES_MAX = 10
_SHARING_CHANGES_PER_PASS = 50
_AUDITED_FAILURES_MAX = 20


@dataclass
class _SharingOutcome:
    """What one sharing pass did: who it couldn't change, and whether more remains."""

    revokes_failed: list[str] = field(default_factory=list)
    grants_failed: list[str] = field(default_factory=list)
    reason: str = ""
    more: bool = False

    @property
    def ok(self) -> bool:
        return not (self.revokes_failed or self.grants_failed or self.reason)


# A person's account, e.g. ``ann@example.com``; never a group name or a path segment.
_PERSONAL_ACCOUNT = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+")


def _task_id(automation_id: str) -> str:
    """The managed task's id; links set up by earlier versions stored ``owner/id``."""
    return automation_id.rpartition("/")[2]


def relay_marker(binding: SlackBinding) -> str:
    """Text every watcher prompt for *binding* contains, so a lost create is found again."""
    return f"/v1/slack-relay/{binding.id}"


class SlackProvisioner:
    """Keeps each link's watcher automation in step with Project settings."""

    def __init__(
        self,
        config: SlackAutomationConfig,
        store: ProjectSlackStore,
        *,
        connection_store: Any,
        connection_client: Any,
        client: AutomationClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        host_registry: Any = None,
        conversations: Any = None,
        projects: Any = None,
    ) -> None:
        self.config = config
        self._store = store
        self._projects = projects
        self._share_tasks: dict[str, asyncio.Task[None]] = {}
        self._resync: set[str] = set()
        self._sharing_retries: dict[str, int] = {}
        self._connections = connection_store
        self._connection_client = connection_client
        self._fixed_client = client
        self._transport = transport
        self._host_registry = host_registry
        self._conversations = conversations

    def _client(self, binding: SlackBinding) -> AutomationClient:
        if self._fixed_client is not None:
            return self._fixed_client
        return AutomationClient(self.config.api_url_for(binding), transport=self._transport)

    async def _lead_host(self, project: Project, owner_user_id: str) -> ViaHost | None:
        """The Lead's host, when it is connected and is the owner's own host."""
        if self._host_registry is None or self._conversations is None:
            return None
        if not project.main_session_id:
            return None
        lead = await asyncio.to_thread(
            self._conversations.get_conversation, project.main_session_id
        )
        host_id = getattr(lead, "host_id", None)
        if not host_id:
            return None
        connection = self._host_registry.get(host_id)
        if connection is None or connection.owner != owner_user_id:
            return None
        return ViaHost(self._host_registry, connection)

    async def _credential(self, project: Project, binding: SlackBinding) -> str | ViaHost:
        """How to reach the automation API as the owner: their Lead's host, else a token.

        :raises AutomationAuthError: neither is available, or the link was set up by
            someone who no longer owns the project, whose sign-in must never be used.
        """
        if project.user_id is not None and not same_user_id(
            binding.owner_user_id, project.user_id
        ):
            raise AutomationAuthError(PREVIOUS_OWNER_LINK)
        via_host = await self._lead_host(project, binding.owner_user_id)
        if via_host is not None:
            return via_host
        return await self._owner_token(
            binding.owner_user_id, _host(self.config.api_url_for(binding))
        )

    async def _owner_token(self, owner_user_id: str, automation_host: str) -> str:
        """The owner's server-side access token for the automation workspace.

        :raises AutomationAuthError: not connected, connected elsewhere, or expired.
        """
        from omnigent.server.databricks_identity import resolve_databricks_token

        resolved = None
        if self._connections is not None and self._connection_client is not None:
            resolved = await resolve_databricks_token(
                owner_user_id, store=self._connections, client=self._connection_client
            )
        if resolved is None:
            raise AutomationAuthError(
                "The project Lead's host isn't connected, so the channel watcher can't be set "
                "up. Start the Lead (or its host) and retry; or connect Databricks to "
                f"{automation_host} under Settings → Connections"
            )
        token, workspace_host = resolved
        if _host(workspace_host) != automation_host:
            raise AutomationAuthError(
                f"The project owner's Databricks connection is for {_host(workspace_host)}, "
                f"not {automation_host}; reconnect it there, then retry"
            )
        return token

    def _task(self, project: Project, binding: SlackBinding) -> dict[str, Any]:
        """The managed API's flat create/update fields for this link's watcher."""
        destination = binding.destination or {}
        services = destination.get("mcp_services")
        model = destination.get("model") or self.config.model or DEFAULT_MANAGER_MODEL
        label = f"#{binding.channel_name}" if binding.channel_name else binding.channel_id
        task: dict[str, Any] = {
            "name": f"{AUTOMATION_NAME_PREFIX} {project.name} ← {label}",
            "prompt": watcher_prompt(
                project_name=project.name,
                binding=binding,
                relay_url=self.config.relay_url_for(binding),
                model=self.config.worker_model or DEFAULT_WORKER_MODEL,
                workspace_host=self.config.factory_workspace_host,
            ),
            "rrule": self.config.rrule,
            "agent_id": agent_id_for(destination.get("agent") or self.config.agent),
            "timezone": "UTC",
            "execution_target": EXECUTION_TARGET,
            "session_mode": SESSION_MODE,
            "reasoning_effort": "medium",
        }
        selected = (
            [name.strip() for name in services.split(",") if name.strip()]
            if services is not None
            else list(self.config.mcp_services)
        )
        if selected:
            task["mcp_services"] = selected
        if model:
            task["model_override"] = model
        return task

    async def _find(
        self, client: AutomationClient, token: str | ViaHost, binding: SlackBinding
    ) -> str | None:
        """The id of a watcher an earlier, interrupted setup already created."""
        marker = relay_marker(binding)
        for task in await client.list(token):
            if marker in str(task.get("prompt") or "") and task.get("id"):
                return str(task["id"])
        return None

    async def _fail(
        self,
        project_id: str,
        exc: Exception,
        *,
        actor_user_id: str | None,
        keep: str | None = None,
    ) -> SlackBinding:
        state = "needs_reconnect" if isinstance(exc, AutomationAuthError) else "error"
        return await asyncio.to_thread(
            self._store.set_state,
            project_id,
            keep or state,
            actor_user_id=actor_user_id,
            last_error=str(exc)[:1000],
            action=f"provision_{state}",
        )

    async def provision(
        self, project: Project, binding: SlackBinding, *, actor_user_id: str | None
    ) -> SlackBinding:
        """Create or update the watcher and switch it on; the link ends ``active``.

        Retrying is safe: creation is keyed on the link's id, so a lost response
        can't leave two watchers.
        """
        waiting = None
        if not self.config.api_url_for(binding):
            waiting = MISSING_AUTOMATION_URL
        elif not self.config.relay_url_for(binding):
            waiting = "The project owner needs to save this link once to set where it calls back"
        elif not self.config.factory_workspace_host:
            waiting = (
                "The factory app's workspace is unknown. Its runtime must supply DATABRICKS_HOST "
                "so the Slack automation signs in to the correct workspace; then Retry"
            )
        if waiting is not None:
            return await asyncio.to_thread(
                self._store.set_state,
                project.id,
                "claimed",
                actor_user_id=actor_user_id,
                last_error=waiting,
                action="provision_waiting",
            )
        client = self._client(binding)
        try:
            self.config.check_bot_identity(binding)
            token = await self._credential(project, binding)
            task = self._task(project, binding)
            # No idempotency key on create: find a watcher a lost answer left behind.
            task_id = _task_id(binding.automation_id or "") or await self._find(
                client, token, binding
            )
            result: dict[str, Any] | None = None
            if task_id:
                try:
                    # An empty selection clears services an earlier version chose.
                    fields = {"mcp_services": [], **task, "state": _ACTIVE}
                    result = await client.update(token, task_id, fields)
                except AutomationNotFoundError:
                    task_id = None
            if not task_id:
                result = await client.create(token, task)
                task_id = str(result.get("id") or "")
                if not task_id:
                    raise AutomationError("The automation service didn't return the new task's id")
                if result.get("state") != _ACTIVE:
                    result = await client.set_state(token, task_id, _ACTIVE)
        except (AutomationAuthError, AutomationError) as exc:
            return await self._fail(project.id, exc, actor_user_id=actor_user_id)
        state = (result or {}).get("state")
        if state != _ACTIVE:
            # Keep the id so a retry updates this watcher instead of making another.
            return await asyncio.to_thread(
                self._store.set_state,
                project.id,
                "error",
                actor_user_id=actor_user_id,
                last_error=f"The watcher was saved but is {state or 'not running'}; retry",
                automation_id=task_id,
                action="provision_error",
            )
        # A configured bot is pinned as the link activates, so the watcher's first /state
        # read already has it and skips discovery.
        bot_identity = (
            (self.config.bot_team_id, self.config.bot_user_id) if self.config.bot_user_id else None
        )
        try:
            active = await asyncio.to_thread(
                self._store.set_state,
                project.id,
                "active",
                actor_user_id=actor_user_id,
                automation_id=task_id,
                action="provisioned",
                bot_identity=bot_identity,
            )
        except OmnigentError as exc:
            if exc.code != ErrorCode.CONFLICT:
                raise
            # Another bot was pinned meanwhile; the relay refuses a link that isn't active.
            return await asyncio.to_thread(
                self._store.set_state,
                project.id,
                "error",
                actor_user_id=actor_user_id,
                last_error=exc.message,
                automation_id=task_id,
                action="provision_error",
            )
        self.sync_sharing(project)
        return active

    def sync_sharing(self, project: Project) -> asyncio.Task[None]:
        """Share the watcher with the project's current members, in the background.

        One sync runs per project at a time; a membership change while it runs
        triggers one more pass, so the grants always end at the latest membership.
        """
        self._resync.add(project.id)
        running = self._share_tasks.get(project.id)
        if running is not None and not running.done():
            return running

        async def run() -> None:
            outcome = _SharingOutcome()
            while project.id in self._resync:
                self._resync.discard(project.id)
                try:
                    outcome = await self._reconcile_sharing(project)
                except Exception as exc:  # a background share must not crash the server
                    outcome = _SharingOutcome(reason=str(exc)[:300] or type(exc).__name__)
                    _logger.warning("Couldn't update the Slack watcher's sharing", exc_info=True)
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            self._store.record,
                            project.id,
                            "watcher_sharing_failed",
                            detail={"error": outcome.reason},
                        )
                if outcome.more:
                    self._resync.add(project.id)
            # A failed pass, such as a revoke while the owner's host is offline, is
            # retried a few times so a removed member doesn't keep access.
            retries = self._sharing_retries.pop(project.id, 0)
            if not outcome.ok and retries < len(_SHARING_RETRY_S):
                self._sharing_retries[project.id] = retries + 1
                asyncio.get_running_loop().call_later(
                    _SHARING_RETRY_S[retries], self.sync_sharing, project
                )

        task = asyncio.create_task(run(), name=f"slack-watcher-sharing-{project.id}")
        self._share_tasks[project.id] = task
        task.add_done_callback(
            lambda done: (
                self._share_tasks.pop(project.id, None)
                if self._share_tasks.get(project.id) is done
                else None
            )
        )
        return task

    async def _reconcile_sharing(self, project: Project) -> _SharingOutcome:
        """One bounded pass: revoke anyone who left, then grant Read to missing members.

        The watcher belongs to the link, so grants for people outside the project
        are removed too. Only personal accounts (``name@domain``) are shared. A pass
        makes at most ``_SHARING_CHANGES_PER_PASS`` changes and asks for another when
        more remain.
        """
        if self._projects is None:
            return _SharingOutcome()
        binding = await asyncio.to_thread(self._store.get, project.id)
        if binding is None or not binding.automation_id:
            return _SharingOutcome()
        shares = await asyncio.to_thread(
            self._projects.list_shares, project.id, user_id=project.user_id
        )
        members = {
            share.user_id for share in shares if _PERSONAL_ACCOUNT.fullmatch(share.user_id)
        } - {binding.owner_user_id}
        client, task_id = self._client(binding), _task_id(binding.automation_id)
        token = await self._credential(project, binding)
        granted, complete = await client.grants(token, task_id)
        # The managed server may store an ID in another case, so IDs compare casefolded.
        # Revokes go first, so a slow grant never delays removing someone who left.
        wanted = {member.casefold() for member in members}
        has = {grantee.casefold() for grantee in granted}
        changes = [
            (user_id, False) for user_id in sorted(granted) if user_id.casefold() not in wanted
        ]
        outcome = _SharingOutcome()
        if complete:
            changes += [
                (user_id, True) for user_id in sorted(members) if user_id.casefold() not in has
            ]
        else:
            # An unread page may already hold a member's grant, so only people seen to
            # have left are changed, and the pass fails rather than looping on a partial read.
            outcome.reason = (
                "the watcher has more grants than a sync reads; only those read were checked"
            )
        for user_id, grant in changes[:_SHARING_CHANGES_PER_PASS]:
            try:
                if grant:
                    await client.share(token, task_id, user_id)
                else:
                    await client.unshare(token, task_id, user_id)
            except (AutomationAuthError, AutomationError) as exc:
                (outcome.grants_failed if grant else outcome.revokes_failed).append(user_id)
                outcome.reason = str(exc)[:300]
        outcome.more = len(changes) > _SHARING_CHANGES_PER_PASS and outcome.ok
        failed = outcome.revokes_failed + outcome.grants_failed
        if not outcome.ok:
            await asyncio.to_thread(
                self._store.record,
                project.id,
                "watcher_sharing_failed",
                binding_id=binding.id,
                detail={
                    "failed": len(failed),
                    "user_ids": failed[:_AUDITED_FAILURES_MAX],
                    "reason": outcome.reason,
                },
            )
        return outcome

    async def pause(
        self, project: Project, binding: SlackBinding, *, actor_user_id: str | None
    ) -> SlackBinding:
        """Pause the watcher; the link becomes ``disabled`` and keeps its channel."""
        if binding.automation_id:
            try:
                token = await self._credential(project, binding)
                await self._client(binding).set_state(
                    token, _task_id(binding.automation_id), _PAUSED
                )
            except (AutomationAuthError, AutomationError) as exc:
                # Disabled here regardless: the relay refuses a disabled link's calls.
                return await self._fail(
                    project.id, exc, actor_user_id=actor_user_id, keep="disabled"
                )
        return await asyncio.to_thread(
            self._store.set_state, project.id, "disabled", actor_user_id=actor_user_id
        )

    async def remove(
        self, project: Project, binding: SlackBinding, *, actor_user_id: str | None
    ) -> None:
        """Delete the watcher before the link is released.

        A watcher that can't be deleted is recorded; it can do nothing once the
        link is gone, because the relay refuses calls for unknown links.
        """
        if not binding.automation_id:
            return
        try:
            token = await self._credential(project, binding)
            await self._client(binding).delete(token, _task_id(binding.automation_id))
        except (AutomationAuthError, AutomationError) as exc:
            await asyncio.to_thread(
                self._store.record,
                project.id,
                "automation_orphaned",
                binding_id=binding.id,
                actor_user_id=actor_user_id,
                detail={"automation_id": binding.automation_id, "error": str(exc)[:500]},
            )

    async def overlaps(self, project: Project, binding: SlackBinding) -> list[str]:
        """Other automations of the owner that also watch this channel (best effort).

        Uniqueness here can't stop another server or a hand-made automation from
        watching the same channel; this only finds the owner's own.
        """
        if not binding.automation_id:
            return []
        try:
            token = await self._credential(project, binding)
            own_id = _task_id(binding.automation_id)
            tasks = await self._client(binding).list(token)
        except (AutomationAuthError, AutomationError):
            return []
        found = []
        for task in tasks:
            if str(task.get("id")) == own_id:
                continue
            if binding.channel_id in str(task.get("prompt") or ""):
                found.append(str(task.get("name") or task.get("id")))
        return found
