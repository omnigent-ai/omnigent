// Guards Factory flows and bounded sharing through real hooks and HTTP adapters.
import { useState, type ReactNode } from "react";
import { Toaster, toast } from "sonner";
import { MANAGED_CONNECTION_MESSAGE } from "@/hooks/useFactoryWatcher";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
  type DefaultOptions,
} from "@tanstack/react-query";
import {
  Link,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { CreateScheduledTaskDialog } from "@/components/scheduled/CreateScheduledTaskDialog";
import { ProjectSettingsDialog } from "@/shell/ProjectSettingsDialog";
import type { ProjectSummary } from "@/hooks/useConversations";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { TaskDetailPage } from "@/pages/TaskDetailPage";
import { TasksPage } from "@/pages/TasksPage";
import { registeredPaletteCommands } from "@/test/paletteCommands";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import {
  FALLBACK_SERVER_INFO,
  resetServerInfoForTests,
  resolveServerInfo,
  type ServerInfo,
} from "@/lib/capabilities";
import {
  factoryKeys,
  type ConnectionRule,
  type ConnectionRuleProvider,
  type WatcherAction,
  type FactoryShare,
  type FactoryShareLevel,
  type FactoryStage,
  type ProjectConnections,
  type ProjectIdentity,
  type SlackLink,
  type Ticket,
  type TicketAttachment,
  type TicketEdit,
  type TicketEvent,
  type TicketPullRequestRead,
  type TicketSignOffs,
  type TicketSession,
} from "@/lib/factoryApi";
import { setOmnigentHostConfig } from "@/lib/host";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { resolveIdentity } from "@/lib/identity";
import { sessionUpdatesSocket, type SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import { writeAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import {
  decodeTriggerPrompt,
  triggerServiceName,
  TRIGGER_TEMPLATES,
  encodeTriggerPrompt,
  emptyTriggerFields,
  stripTriggerHeader,
} from "@/components/scheduled/triggerTemplates";
import { projectByIdKey } from "@/lib/projectsApi";
import { projectConnectionPath } from "./projectHomeNavigation";
import { listScheduledTasks } from "@/lib/scheduledTasksApi";
import { FactoryProjectAutomations } from "./FactoryProjectAutomations";
import { FactoryConnectionsMenu } from "./FactoryConnectionsMenu";
import { FactoryOptInField } from "./FactoryOptInField";
import { FactoryShareDialog } from "./FactoryShareDialog";
import { FactoryTicketActivity } from "./FactoryTicketActivity";
import { FactoryProjectGate } from "./FactoryTicketBoard";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import {
  ProjectHomeTitle,
  ProjectHomeHeaderActions,
  useProjectBoardSearchStore,
} from "./ProjectHomeHeader";
import { clearFactoryDraftsForTests } from "./factoryTicketDrafts";
import { TICKET_ACTIVITY_ORDER_STORAGE_KEY } from "./ticketActivityOrder";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const TICKET = `${PROJECT}/tickets/${TICKET_ID}`;
const LINKS = `${PROJECT}/slack/links`;
const CONNECTIONS = `${PROJECT}/factory/connections`;
const OWNER = "owner@example.com";
/** Reply settings a connection reads with before anyone saves them. */
const REPLIES = {
  allow_lead_reply: true,
  ask_ticket_link: false,
  post_as_bot: false,
  post_as_bot_available: false,
};
const PERSON = "reader@example.com";
const PR = "https://github.com/example/repo/pull/7";
const INFO = {
  ...FALLBACK_SERVER_INFO,
  features: { factory: true },
  factory_available: true,
  factory_ticket_events_newest_first: true,
  ticket_activity_push: false,
};
const STAGES: FactoryStage[] = [
  { id: "open", name: "Open", instructions: "", is_complete: false, outcome: null },
  { id: "done", name: "Done", instructions: "", is_complete: true, outcome: "done" },
];
const ROLES: ProjectIdentity[] = [
  {
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: true,
    retired: null,
  },
  {
    id: "b".repeat(32),
    name: "Engineer",
    is_lead: false,
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    retired: null,
  },
];

function newTicket(): Ticket {
  return {
    id: TICKET_ID,
    title: "Fix the login redirect",
    description: "It loops after **sign-in**.",
    stage_id: "open",
    labels: [],
    related_ids: [],
    latest_update: null,
    requested_by: OWNER,
    comment_count: 0,
    last_position: 0,
    updated_at: 1_700_000_100,
    ask: null,
  };
}

function comment(position: number, text: string): TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind: "comment",
    user_id: OWNER,
    session_id: null,
    payload: { text },
    created_at: 1_700_000_000 + position,
  };
}

const page = <T,>(data: T[], next_cursor: string | null = null) => ({
  object: "list",
  data,
  next_cursor,
});
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
const clients: QueryClient[] = [];
let unhandled: string[] = [];

/** Stateful HTTP boundary: writes change what subsequent reads and components see. */
function serve({
  enabled = true,
  push = false,
  betaAvailable = true,
  headerControls = false,
  links = [] as SlackLink[],
  repairFails = false,
  routingRefusals = 0,
  config = { host_type: "managed" },
}: {
  enabled?: boolean;
  push?: boolean;
  betaAvailable?: boolean;
  headerControls?: boolean;
  links?: SlackLink[];
  repairFails?: boolean;
  routingRefusals?: number;
  config?: Record<string, unknown>;
} = {}) {
  let remainingRoutingRefusals = routingRefusals;
  let projectConfig = config;
  const state = {
    enabled,
    agents: [{ id: "intake-agent", name: "intake", harness: null as string | null, skills: [] }],
    ownedProjects: [{ id: PROJECT_ID, name: "Payments" }] as ProjectSummary[],
    permissionLevel: LEVEL_MANAGE,
    settingsGate: null as Promise<void> | null,
    projectSaveGate: null as Promise<void> | null,
    projectReadGate: null as Promise<void> | null,
    taskRows: [] as Record<string, unknown>[],
    taskCreates: [] as Record<string, unknown>[],
    taskEdits: [] as Record<string, unknown>[],
    refuseTasks: false,
    cloneConflict: null as string | null,
    shareConflict: null as string | null,
    runConflict: "This watcher is being repaired; retry when repair finishes.",
    refuseLinks: false,
    refuseReplySettings: false,
    ruleRows: [] as ConnectionRule[],
    ruleQueries: [] as URLSearchParams[],
    ruleGate: null as Promise<void> | null,
    ruleGateProvider: null as ConnectionRuleProvider | null,
    rulePageSize: 50,
    ruleFailureAfter: undefined as string | null | undefined,
    missingLinks: false,
    connectionsError: null as "unsupported" | "resource" | null,
    refuseSettings: false,
    refuseProjectConfig: false,
    settingsFailure: null as 500 | "network" | null,
    claimedChannel: false,
    repairFails,
    ticket: newTicket(),
    ticketReadGate: null as Promise<void> | null,
    ticketStatus: null as number | null,
    sectionStatus: null as number | null,
    sectionStatuses: {} as Record<string, number>,
    attachmentFailureGate: null as Promise<void> | null,
    ticketResponseRequestCount: 0,
    attachments: [] as TicketAttachment[],
    sessions: [] as TicketSession[],
    signOffs: null as TicketSignOffs | null,
    stages: structuredClone(STAGES),
    roles: structuredClone(ROLES),
    events: [comment(0, "Initial report")],
    eventPageSize: 50,
    eventQueries: [] as URLSearchParams[],
    eventGate: null as Promise<void> | null,
    eventGateAfter: undefined as string | undefined,
    ignoreBeforePosition: false,
    ignoreSincePosition: false,
    ignoreNewestFirst: false,
    repeatEventCursor: false,
    eventStatus: null as number | null,
    outputs: [] as { url: string }[],
    statuses: null as TicketPullRequestRead[] | null,
    shares: [] as FactoryShare[],
    grantableLevels: undefined as FactoryShareLevel[] | undefined,
    links: [...links],
    linkQueries: [] as URLSearchParams[],
    linksNextCursor: null as string | null,
    connections: {
      object: "project.connections",
      configured_count: 0,
      configured_count_more: false,
      source_scan_complete: true,
      sources: [],
      slack_count: 0,
      slack_count_more: false,
    } as ProjectConnections,
    seen: -1,
    refuseEdit: false,
    editGate: null as Promise<void> | null,
    commentGate: null as Promise<void> | null,
    commentResponseGate: null as Promise<void> | null,
    commentLabels: null as Ticket["labels"] | null,
    refuseComment: false,
    shareGate: null as Promise<void> | null,
    refuseShare: false,
    requests: [] as string[],
    calls: [] as {
      method: string;
      path: string;
      body: unknown;
      sliceKey: string | null;
      replay: string | null;
    }[],
    ticketQueries: [] as URLSearchParams[],
    ticketListGate: null as Promise<void> | null,
    lanePages: new Map<string, { data: Ticket[]; next_cursor: string | null }>(),
  };
  const ticketKind = () => state.ticket.labels.find((label) => label.key === "kind")?.value ?? "";
  const settings = () => ({
    enabled: state.enabled,
    beta_available: betaAvailable,
    mandate: "",
    permission_level: state.permissionLevel,
    ...(headerControls
      ? {
          ticket_filters: true,
          ticket_filter_groups: ["kind", "owner"],
          ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
        }
      : {}),
    stages: { stages: state.stages },
  });
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const requestUrl = new URL(String(input), "http://localhost");
    const path = requestUrl.pathname;
    const method = init?.method ?? "GET";
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : {};
    state.requests.push(`${method} ${path}`);
    state.calls.push({
      method,
      path,
      body,
      sliceKey: new Headers(init?.headers).get("x-databricks-omnigent-slice-key"),
      replay: new Headers(init?.headers).get("x-omnigent-manager-setup-replay"),
    });
    if (method === "POST" && path.startsWith(LINKS) && remainingRoutingRefusals-- > 0)
      return json({ error: { code: "wrong_replica", slice_key: "owner-host" } }, 400);
    if (path === "/v1/me") return json({ user_id: OWNER });
    if (path === "/v1/info")
      return json({ ...INFO, ticket_activity_push: push, factory_project_updates: push });
    if (path === "/v1/scheduled-tasks" && method === "POST") {
      state.taskCreates.push(body);
      const row = { ...body, id: "created-task", state: "active", owner_user_id: OWNER };
      state.taskRows.push(row);
      return json(row);
    }
    if (path.startsWith("/v1/scheduled-tasks/") && path.endsWith("/permissions")) {
      return method === "GET"
        ? json({ permissions: [], next_cursor: null })
        : json({ error: { code: "forbidden", message: state.shareConflict } }, 403);
    }
    if (path.startsWith("/v1/scheduled-tasks/") && path.endsWith("/clone") && method === "POST")
      return json({ error: { code: "conflict", message: state.cloneConflict } }, 409);
    if (path.startsWith("/v1/scheduled-tasks/") && path.endsWith("/run") && method === "POST")
      return json({ error: { code: "conflict", message: state.runConflict } }, 409);
    if (path.startsWith("/v1/scheduled-tasks/") && method === "GET") {
      if (path.endsWith("/runs")) return json({ runs: [] });
      const row = state.taskRows.find((task) => task.id === path.split("/").at(-1));
      return row ? json(row) : json({ detail: "Not found" }, 404);
    }
    if (path.startsWith("/v1/scheduled-tasks/") && method === "PATCH") {
      state.taskEdits.push(body);
      const row = state.taskRows.find((task) => task.id === path.split("/").at(-1));
      if (!row) return json({ detail: "Not found" }, 404);
      Object.assign(row, body);
      return json(row);
    }
    if (path === "/v1/scheduled-tasks")
      return state.refuseTasks
        ? json({ error: { message: "PRIVATE provider detail", code: "unavailable" } }, 503)
        : json({ scheduled_tasks: state.taskRows });
    if (path === "/v1/agents")
      return json({
        data: state.agents,
        has_more: false,
      });
    if (path === "/v1/hosts")
      return json({
        hosts: [{ host_id: "intake-host", name: "Synthetic host", status: "online" }],
      });
    if (path === "/v1/hosts/intake-host/filesystem")
      return json({
        data: [{ name: "repo", path: "/work/repo", type: "directory" }],
        has_more: false,
      });
    if (path === "/v1/hosts/intake-host/worktrees") return json({ data: [] });
    if (path === "/v1/harnesses") return json({ data: [] });
    if (path === "/v1/sessions") return json({ data: [], has_more: false, last_id: null });
    if (path === "/v1/projects") return json({ data: state.ownedProjects, has_more: false });
    if (path === "/v1/sessions/projects") return json(state.ownedProjects);
    if (path === PROJECT) {
      if (method === "GET" && state.projectReadGate) await state.projectReadGate;
      if (method === "GET" && state.refuseProjectConfig)
        return json({ detail: "Project settings unavailable" }, 503);
      if (method === "PATCH") {
        if (state.projectSaveGate) await state.projectSaveGate;
        projectConfig = body.config;
      }
      return json({
        id: PROJECT_ID,
        name: "Payments",
        config: { ...projectConfig, factory: { enabled: state.enabled } },
      });
    }
    if (path === `${PROJECT}/factory`) {
      if (state.settingsGate) await state.settingsGate;
      if (state.settingsFailure === "network") throw new TypeError("Failed to fetch");
      if (state.settingsFailure !== null)
        return json({ error: { message: "Settings unavailable" } }, state.settingsFailure);
      if (state.refuseSettings) return json({ error: { message: "Settings unavailable" } }, 503);
      if (method === "PUT") state.enabled = body.enabled;
      if (method === "GET" && !state.enabled)
        return json({ error: { code: "not_found", message: "Project not found" } }, 404);
      return json(settings());
    }
    if (path === CONNECTIONS) {
      if (state.connectionsError === "unsupported") return json({ detail: "Not Found" }, 404);
      if (state.connectionsError === "resource")
        return json({ error: { code: "not_found", message: "Project not found" } }, 404);
      return json(state.connections);
    }
    if (path === `${PROJECT}/connections/rules`) {
      state.ruleQueries.push(new URLSearchParams(requestUrl.search));
      if (state.ruleGate && requestUrl.searchParams.get("provider") === state.ruleGateProvider)
        await state.ruleGate;
      const after = requestUrl.searchParams.get("after");
      if (state.ruleFailureAfter === after)
        return json({ error: { code: "unavailable", message: "Try again" } }, 422);
      if (after && !after.startsWith("cursor:"))
        return json({ error: { code: "invalid_cursor" } }, 422);
      const rows = state.ruleRows
        .filter((rule) => rule.provider === requestUrl.searchParams.get("provider"))
        .sort((a, b) => a.id.localeCompare(b.id))
        .filter((rule) => !after || rule.id.localeCompare(after.slice(7)) > 0);
      const data = rows.slice(0, state.rulePageSize);
      return json(
        page(data, rows.length > data.length ? `cursor:${data[data.length - 1].id}` : null),
      );
    }
    if (path.endsWith("/reply-settings") && method === "PUT") {
      if (state.refuseReplySettings)
        return json({ error: { code: "conflict", message: "Reply settings changed" } }, 409);
      const row = [...state.links, ...state.ruleRows].find(
        (current) => current.id === path.split("/").at(-2),
      );
      // The server stores Ask and Post as @omni off while Allow is off.
      const allow = body.allow_lead_reply;
      Object.assign(row!, {
        allow_lead_reply: allow,
        ask_ticket_link: allow && body.ask_ticket_link,
        post_as_bot: allow && body.post_as_bot === true,
      });
      return json(row);
    }
    if (path === `${PROJECT}/factory/stages` && method === "PUT") {
      state.stages = body.stages;
      return json({ stages: state.stages });
    }
    if (path === `${PROJECT}/factory/beta/spend`)
      return json({
        unit: "micro_usd",
        first_day: 0,
        last_day: 0,
        by_day: [],
        total_micros: 0,
        approximate: false,
        approximation_reasons: [],
      });
    if (path === `${PROJECT}/factory/beta/spend/attribution/tickets/${TICKET_ID}`)
      return json({ error: { code: "conflict", message: "Snapshot not calculated" } }, 409);
    if (path === `${PROJECT}/identities`)
      return json({ ...page(state.roles), router_identity_id: null });
    // Turning Factory on starts the Lead; the fake answers with a new session.
    if (path === `${PROJECT}/identities/orchestrator/session` && method === "POST")
      return json({ identity_id: "orchestrator", session_id: "conv_lead", created: true });
    if (path === `${PROJECT}/tickets/summary`)
      return json({
        stages: state.stages.map((stage) => ({
          ...stage,
          count: stage.id === state.ticket.stage_id ? 1 : 0,
          more: false,
        })),
      });
    if (path === `${PROJECT}/tickets/lanes`)
      return json({
        group: requestUrl.searchParams.get("group"),
        lanes: [{ value: ticketKind(), no_value: ticketKind() === "" }],
        next_cursor: null,
        has_more: false,
      });
    if (path === `${PROJECT}/tickets/counts`)
      return json({
        group: requestUrl.searchParams.get("group"),
        lanes: requestUrl.searchParams.getAll("value").map((value) => ({
          value,
          stages: state.stages.map((stage) => ({
            id: stage.id,
            count: value === ticketKind() && stage.id === state.ticket.stage_id ? 1 : 0,
            more: false,
          })),
        })),
      });
    if (path === `${PROJECT}/tickets`) {
      state.ticketQueries.push(new URLSearchParams(requestUrl.search));
      const kind = requestUrl.searchParams.get("kind");
      const response = json({
        ...(state.lanePages.get(
          `${requestUrl.searchParams.get("stage_id")}:${requestUrl.searchParams.get("after") ?? ""}`,
        ) ??
          page(
            requestUrl.searchParams.get("stage_id") === state.ticket.stage_id &&
              (kind === null || kind === ticketKind())
              ? [state.ticket]
              : [],
          )),
        ...(kind === null ? {} : { group: "kind", value: kind }),
      });
      const gate = state.ticketListGate;
      state.ticketListGate = null;
      if (gate) await gate;
      return response;
    }
    if (path === `${PROJECT}/read-state`)
      return json(
        page([
          {
            ticket_id: TICKET_ID,
            last_position: state.ticket.last_position,
            seen_position: null,
            unread: true,
          },
        ]),
      );
    if (path === `${PROJECT}/tickets/search`)
      return json(
        page([
          { ...state.ticket, match: { field: "description", snippet: "A login redirect loop" } },
        ]),
      );
    if (path === TICKET) {
      if (method === "GET") {
        const ticket = state.ticketReadGate ? structuredClone(state.ticket) : state.ticket;
        if (state.ticketReadGate) {
          const gate = state.ticketReadGate;
          state.ticketReadGate = null;
          await gate;
        }
        state.ticketResponseRequestCount = state.requests.length;
        if (state.ticketStatus !== null)
          return json({ detail: "Ticket unavailable" }, state.ticketStatus);
        return json(ticket);
      }
      if (method === "PATCH") {
        if (state.refuseEdit)
          return json({ error: { code: "forbidden", message: "Edit refused" } }, 403);
        if (state.editGate) {
          const gate = state.editGate;
          state.editGate = null;
          await gate;
        }
        const { outputs, ...edit } = body as TicketEdit;
        Object.assign(state.ticket, edit);
        if (outputs) state.outputs.push(...outputs.map(({ url }) => ({ url })));
      }
      return json(state.ticket);
    }
    if (state.sectionStatuses[path] !== undefined)
      return json({ detail: "Section unavailable" }, state.sectionStatuses[path]);
    if (
      state.sectionStatus !== null &&
      ["events", "sessions", "attachments", "pull-requests"].some(
        (section) => path === `${TICKET}/${section}`,
      )
    )
      return json({ detail: "Section unavailable" }, state.sectionStatus);
    if (path === `${TICKET}/attachments` && state.attachmentFailureGate) {
      const gate = state.attachmentFailureGate;
      state.attachmentFailureGate = null;
      await gate;
      return json({ detail: "Attachments unavailable" }, 503);
    }
    if (path === `${TICKET}/sign-offs` && method === "POST" && state.signOffs) {
      state.ticket.ask = null;
      state.ticket.last_position += 1;
      state.signOffs = {
        ...state.signOffs,
        snapshot: "b".repeat(64),
        last_position: state.ticket.last_position,
        pending: [],
        approvals: state.signOffs.approvals?.map((row) => ({
          ...row,
          recorded: true,
          action: null,
        })),
      };
      return json(state.signOffs);
    }
    if (path === `${TICKET}/sign-offs` && method === "GET")
      return json(
        state.signOffs ?? {
          snapshot: "a".repeat(64),
          last_position: state.ticket.last_position,
          pending: [],
          approvals: [],
          stored_commits: [],
        },
      );
    if (path === `${TICKET}/events`) {
      const params = requestUrl.searchParams;
      state.eventQueries.push(new URLSearchParams(params));
      if (
        state.eventGate &&
        (state.eventGateAfter === undefined || params.get("after") === state.eventGateAfter)
      )
        await state.eventGate;
      if (state.eventStatus !== null)
        return json({ detail: "Activity unavailable" }, state.eventStatus);
      const descending = !state.ignoreNewestFirst && params.get("newest_first") === "true";
      const after = params.get("after");
      const since = state.ignoreSincePosition ? null : params.get("since_position");
      const before = state.ignoreBeforePosition ? null : params.get("before_position");
      const events = state.events.filter(
        (entry) =>
          (since === null || entry.position > Number(since)) &&
          (before === null || entry.position < Number(before)) &&
          (after === null ||
            (descending ? entry.position < Number(after) : entry.position > Number(after))),
      );
      if (descending) events.reverse();
      const limit = Math.min(state.eventPageSize, Number(params.get("limit")));
      const data = events.slice(0, limit);
      const cursor =
        state.repeatEventCursor && after !== null
          ? after
          : events.length > limit
            ? String(data.at(-1)!.position)
            : null;
      return json(page(data, cursor));
    }
    if (path === `${TICKET}/comments` && method === "POST") {
      if (state.commentGate) await state.commentGate;
      if (state.refuseComment) return json({ detail: "Comment unavailable" }, 503);
      const entry = comment(state.events.length, body.text);
      state.events.push(entry);
      state.ticket.last_position = entry.position;
      state.ticket.comment_count += 1;
      state.ticket.latest_update = body.text;
      state.ticket.updated_at += 1;
      if (state.commentLabels) {
        state.ticket.labels = state.commentLabels;
        const position = state.events.length;
        state.events.push({
          ...comment(position, ""),
          kind: "updated",
          payload: { changes: { labels: state.commentLabels } },
        });
        state.ticket.last_position = position;
      }
      const response = json({ ticket: state.ticket, comment: entry });
      if (state.commentResponseGate) await state.commentResponseGate;
      return response;
    }
    if (path === `${TICKET}/seen`) {
      state.seen = body.position;
      return json({ ticket_id: TICKET_ID, seen_position: state.seen });
    }
    if (path === `${TICKET}/pull-requests`) return json(page(state.outputs));
    if (path === `${TICKET}/pull-requests/status`)
      return json(
        page(
          state.statuses ??
            state.outputs.map(({ url }) => ({
              url,
              state: "OPEN" as const,
              is_draft: false,
              merge_state_status: null,
              checks_supported: true,
              checks: { failing: 0, pending: 0, total: 1, partial: false },
            })),
        ),
      );
    if (path === `${TICKET}/sessions`) return json(page(state.sessions));
    if (path === `${TICKET}/attachments`) return json(page(state.attachments));
    if ([`${PROJECT}/files`, `${PROJECT}/files/folders`].includes(path)) return json(page([]));
    if (path === `${PROJECT}/factory/shares`)
      return json({ ...page(state.shares), grantable_levels: state.grantableLevels });
    if (path.startsWith(`${PROJECT}/factory/shares/`)) {
      await state.shareGate;
      if (state.refuseShare)
        return json({ error: { code: "conflict", message: "Sharing did not finish" } }, 409);
      const user_id = decodeURIComponent(path.slice(`${PROJECT}/factory/shares/`.length));
      state.shares = state.shares.filter((share) => share.user_id !== user_id);
      if (method === "DELETE") return new Response(null, { status: 204 });
      const share: FactoryShare = { user_id, level: body.level, factory_enabled: true };
      state.shares.push(share);
      return json(share);
    }
    if (path === `${PROJECT}/slack/links`) {
      if (method === "GET") state.linkQueries.push(new URLSearchParams(requestUrl.search));
      if (state.missingLinks)
        return json({ error: { code: "not_found", message: "Project not found" } }, 404);
      if (state.refuseLinks)
        return json({ error: { message: "Linked channels unavailable" } }, 503);
      if (method === "POST") {
        if (state.claimedChannel)
          return json(
            { error: { code: "conflict", message: "Channel belongs to another project" } },
            409,
          );
        const link: SlackLink = {
          id: "channel-link",
          channel_id: body.channel_id,
          channel_name: body.channel_name ?? null,
          team_id: body.team_id ?? null,
          linked_by: OWNER,
          linked_at: 1,
          manager_task_id: "watcher-task",
          created_manager_task_id: "watcher-task",
          desired_state: "active",
          manager_state: "active",
          ...REPLIES,
        };
        state.links.push(link);
        return json(link, 201);
      }
      return json({ ...page(state.links), next_cursor: state.linksNextCursor });
    }
    if (path.startsWith(`${LINKS}/`) && path.endsWith("/repair") && method === "POST") {
      if (state.repairFails)
        return json({ error: { code: "conflict", message: "Repair unavailable" } }, 409);
      const id = path.slice(LINKS.length + 1, -"/repair".length);
      state.links = state.links.map((link) =>
        link.id === id
          ? {
              ...link,
              manager_task_id: "repaired-watcher",
              created_manager_task_id: "repaired-watcher",
              desired_state: link.desired_state ?? "active",
              manager_state: link.desired_state === "paused" ? "paused" : "lead_not_started",
            }
          : link,
      );
      return json(state.links.find((link) => link.id === id));
    }
    if (path.startsWith(`${LINKS}/`) && /\/(pause|resume)$/.test(path) && method === "POST") {
      const parts = path.split("/");
      const id = parts.at(-2);
      const desired = parts.at(-1) === "pause" ? "paused" : "active";
      state.links = state.links.map((link) =>
        link.id === id ? { ...link, desired_state: desired, manager_state: desired } : link,
      );
      return json(state.links.find((link) => link.id === id));
    }
    if (path.startsWith(`${LINKS}/`) && method === "DELETE") {
      state.links = state.links.filter((link) => link.id !== path.slice(LINKS.length + 1));
      return json({ deleted: true });
    }
    // The owner's ⋯ menu counts waiting mandate proposals; none wait here.
    if (path === `${PROJECT}/factory/mandate-proposals` && method === "GET")
      return json({ items: [], next_cursor: null });
    // Project settings' repository picker lists GitHub repos; none are connected here.
    if (path === "/v1/connections/github/repos" && method === "GET")
      return json({ connected: false, repos: [] });
    unhandled.push(`${method} ${path}`);
    return json(
      { error: { code: "not_found", message: `Unexpected request: ${method} ${path}` } },
      404,
    );
  });
  return state;
}

function mount(
  children: ReactNode,
  entry = `/projects/Payments?ticket=${TICKET_ID}`,
  info: ServerInfo = INFO,
  queryOptions: DefaultOptions["queries"] = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, ...queryOptions }, mutations: { retry: false } },
  });
  clients.push(client);
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>
            <MemoryRouter initialEntries={[entry]}>{children}</MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    ),
  };
}

function TicketView({
  canEdit = true,
  activityPaused = false,
}: {
  canEdit?: boolean;
  activityPaused?: boolean;
}) {
  return (
    <FactoryTicketPanel
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      stages={STAGES}
      canEdit={canEdit}
      activityPaused={activityPaused}
      boardHref="/projects/Payments"
      expanded={false}
      onExpandedChange={() => undefined}
      onClose={() => undefined}
    />
  );
}

function CurrentRoute() {
  return <output aria-label="Current route">{useLocation().search}</output>;
}

function BoardView() {
  const { projectName = "Payments" } = useParams();
  const query = useProjectBoardSearchStore((state) => state.query);
  return (
    <SidebarDataProvider>
      <header aria-label="Project header" className="flex items-center justify-between">
        <ProjectHomeTitle projectName={projectName} />
        <ProjectHomeHeaderActions projectName={projectName} />
      </header>
      <FactoryProjectGate
        projectName={projectName}
        searchQuery={query}
        sessionsBoard={<p>Sessions</p>}
      />
      <CurrentRoute />
    </SidebarDataProvider>
  );
}

it.each([
  { name: "ordinary project with projectId", withProjectId: true, result: "sessions" },
  { name: "ordinary project without projectId", withProjectId: false, result: "sessions" },
  { name: "legacy ordinary project", withProjectId: false, result: "legacy-sessions" },
  { name: "Factory with projectId", withProjectId: true, result: "board" },
  { name: "HTTP 500 with projectId", withProjectId: true, result: 500 },
  { name: "network failure with projectId", withProjectId: true, result: "network" },
  { name: "unowned projectId with HTTP 404", withProjectId: true, result: 404 },
] as const)("renders the correct project view for $name", async ({ withProjectId, result }) => {
  const showsSessions = result === "sessions" || result === "legacy-sessions";
  const server = serve({ enabled: !showsSessions && result !== 404 });
  if (result === "sessions") {
    // A failing Factory settings endpoint must not replace this project's Sessions board.
    server.ownedProjects = [{ id: PROJECT_ID, name: "Payments", factory_enabled: false }];
    server.refuseSettings = true;
  }
  if (result === 404) server.ownedProjects = [];
  if (result === 500 || result === "network") server.settingsFailure = result;
  await resolveIdentity();
  mount(
    <Routes>
      <Route path="/projects/:projectName" element={<BoardView />} />
    </Routes>,
    `/projects/Payments${withProjectId ? `?projectId=${PROJECT_ID}` : ""}`,
  );

  if (showsSessions) {
    expect(await screen.findByText("Sessions")).toBeVisible();
  } else if (result === "board") {
    expect(await screen.findByTestId("factory-ticket-board")).toBeVisible();
    expect(await screen.findByText("Fix the login redirect")).toBeVisible();
  } else {
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t load this project’s board.",
    );
  }
  if (!showsSessions) expect(screen.queryByText("Sessions")).toBeNull();
  if (result !== "board") expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
  if (showsSessions || result === "board")
    expect(screen.queryByText("Couldn’t load this project’s board.")).toBeNull();
  const expectedSettingsRequests = result === "sessions" ? [] : [`GET ${PROJECT}/factory`];
  expect(server.requests.filter((request) => request === `GET ${PROJECT}/factory`)).toEqual(
    expectedSettingsRequests,
  );
  expect(server.requests.filter((request) => request === "GET /v1/sessions/projects")).toEqual([
    "GET /v1/sessions/projects",
  ]);
  expect(server.requests).not.toContain("GET /v1/factory/shared-projects");
  if (result !== "board") {
    expect(server.requests.filter((request) => request.includes("/factory"))).toEqual(
      expectedSettingsRequests,
    );
    expect(server.requests.filter((request) => /\/tickets\b/.test(request))).toEqual([]);
  }
});

/** Opens the share dialog as the project menu's Share does, for its own journeys. */
function ShareOpener({ owner = true }: { owner?: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Share
      </button>
      {open && (
        <FactoryShareDialog
          projectId={PROJECT_ID}
          projectName="Payments"
          owner={owner}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}

function SettingsView() {
  return (
    <>
      <ShareOpener />
      <FactoryOptInField projectId={PROJECT_ID} />
      <ConnectionsView />
    </>
  );
}

it("requires connected-host runtime defaults before enabling Factory", async () => {
  const server = serve({ enabled: false, config: { host_id: "host-1" } });
  await resolveIdentity();
  mount(<SettingsView />);
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());

  fireEvent.click(toggle);

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Choose and save a working directory on the selected host before turning on Factory.",
  );
  expect(server.enabled).toBe(false);
  expect(server.requests.filter((request) => request === `PUT ${PROJECT}/factory`)).toEqual([]);
});

it("keeps disabling Factory available for an incomplete legacy project", async () => {
  const server = serve({ enabled: true, config: { host_id: "host-1" } });
  await resolveIdentity();
  mount(<SettingsView />);
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());

  fireEvent.click(toggle);

  await waitFor(() => expect(toggle).not.toBeChecked());
  expect(server.enabled).toBe(false);
  expect(screen.queryByRole("alert")).toBeNull();
});

it("saves the draft host and working directory before enabling Factory in Project settings", async () => {
  const server = serve({ enabled: false, config: {} });
  await resolveIdentity();
  mount(
    <SidebarDataProvider identityReady={false}>
      <ProjectSettingsDialog
        open
        onOpenChange={() => undefined}
        projectId={PROJECT_ID}
        projectName="Payments"
      />
    </SidebarDataProvider>,
  );
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  fireEvent.click(toggle);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Choose a host for this Factory project.",
  );
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(server.requests).not.toContain(`PATCH ${PROJECT}`);
  expect(server.requests).not.toContain(`PUT ${PROJECT}/factory`);

  fireEvent.pointerDown(screen.getByTestId("project-settings-host"), {
    button: 0,
    pointerType: "mouse",
  });
  fireEvent.click(await screen.findByRole("option", { name: "Synthetic host" }));
  fireEvent.click(toggle);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Choose a working directory on the selected host.",
  );
  await waitFor(() => expect(toggle).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Browse…" }));
  const picker = await screen.findByRole("dialog", { name: "Select working directory" });
  const confirm = within(picker).getByRole("button", { name: "Confirm" });
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
  expect(screen.getByTestId("project-settings-workspace")).toHaveTextContent("/work");

  fireEvent.click(toggle);

  await waitFor(() => expect(toggle).toBeChecked());
  expect(server.enabled).toBe(true);
  const writes = server.calls.filter(
    (call) => call.method === "PATCH" || (call.method === "PUT" && call.path.endsWith("/factory")),
  );
  expect(writes).toEqual([
    expect.objectContaining({
      method: "PATCH",
      path: PROJECT,
      body: { config: { host_id: "intake-host", workspace: "/work", factory: { enabled: false } } },
    }),
    expect.objectContaining({ method: "PUT", path: `${PROJECT}/factory`, body: { enabled: true } }),
  ]);
});

it("locks Project settings inputs while enabling Factory saves the draft", async () => {
  const server = serve({
    enabled: false,
    config: {
      host_id: "intake-host",
      workspace: "/work/repo",
      use_worktree: true,
      base_branch: "main",
    },
  });
  let finishSave!: () => void;
  server.projectSaveGate = new Promise<void>((resolve) => {
    finishSave = resolve;
  });
  const user = userEvent.setup();
  await resolveIdentity();
  mount(
    <SidebarDataProvider identityReady={false}>
      <ProjectSettingsDialog
        open
        onOpenChange={() => undefined}
        projectId={PROJECT_ID}
        projectName="Payments"
      />
    </SidebarDataProvider>,
  );
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  const branch = screen.getByTestId("project-settings-base-branch");
  fireEvent.change(branch, { target: { value: "save-this" } });
  let finishEnable!: () => void;
  server.settingsGate = new Promise<void>((resolve) => {
    finishEnable = resolve;
  });
  let finishRefetch!: () => void;
  server.projectReadGate = new Promise<void>((resolve) => {
    finishRefetch = resolve;
  });
  const initialReads = server.requests.filter((request) => request === `GET ${PROJECT}`).length;

  fireEvent.click(toggle);
  await waitFor(() => expect(server.requests).toContain(`PATCH ${PROJECT}`));

  expect(branch).toBeDisabled();
  expect(screen.getByTestId("project-settings-host")).toBeDisabled();
  await user.type(branch, "-during-save");
  expect(branch).toHaveValue("save-this");
  expect(server.enabled).toBe(false);

  await act(async () => finishSave());

  await waitFor(() => expect(server.requests).toContain(`PUT ${PROJECT}/factory`));
  await waitFor(() =>
    expect(
      server.requests.filter((request) => request === `GET ${PROJECT}`).length,
    ).toBeGreaterThan(initialReads),
  );
  expect(branch).toBeDisabled();
  await user.type(branch, "-during-enable");
  expect(branch).toHaveValue("save-this");
  expect(server.enabled).toBe(false);

  await act(async () => finishEnable());

  await waitFor(() => expect(toggle).toBeChecked());
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(server.enabled).toBe(true);
  expect(branch).toBeDisabled();
  expect(screen.getByTestId("project-settings-save")).toBeDisabled();
  await user.type(branch, "-during-refetch");
  expect(branch).toHaveValue("save-this");

  // The config GET reads the new Factory state only after the PUT has committed.
  await act(async () => finishRefetch());

  await waitFor(() => expect(branch).toBeEnabled());
  expect(branch).toHaveValue("save-this");
  expect(server.calls.find((call) => call.method === "PATCH")?.body).toEqual({
    config: expect.objectContaining({ base_branch: "save-this" }),
  });
  await user.type(branch, "-after-save");
  expect(branch).toHaveValue("save-this-after-save");
});

it("enables Factory without rewriting unchanged Project settings", async () => {
  writeAlwaysUseWorktree(false);
  const server = serve({
    enabled: false,
    config: { host_id: "intake-host", workspace: "/work/repo", use_worktree: false },
  });
  await resolveIdentity();
  mount(
    <SidebarDataProvider identityReady={false}>
      <ProjectSettingsDialog
        open
        onOpenChange={() => undefined}
        projectId={PROJECT_ID}
        projectName="Payments"
      />
    </SidebarDataProvider>,
  );
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(screen.getByTestId("project-settings-workspace")).toHaveTextContent("/work/repo");
  expect(
    screen.getByText(
      "Factory turns on or off right away; turning it on also saves the settings above.",
    ),
  ).toBeVisible();

  fireEvent.click(toggle);

  await waitFor(() => expect(toggle).toBeChecked());
  expect(server.enabled).toBe(true);
  expect(server.requests).not.toContain(`PATCH ${PROJECT}`);
  expect((await (await fetch(PROJECT)).json()).config.use_worktree).toBe(false);
  expect(server.calls.filter((call) => call.method === "PUT")).toEqual([
    expect.objectContaining({ path: `${PROJECT}/factory`, body: { enabled: true } }),
  ]);
});

it("clears the last-start override and opens the Lead when enabling Factory with restored settings", async () => {
  const config = {
    host_id: "intake-host",
    workspace: "/work/repo",
    agent_id: "intake-agent",
    factory: { enabled: false },
  };
  const server = serve({ enabled: false, config });
  server.roles.splice(1);
  server.agents[0].harness = "test-harness";
  server.agents.push({
    id: "last-start-agent",
    name: "last start",
    harness: "test-harness",
    skills: [],
  });
  writeProjectLaunchDefaults(
    PROJECT_ID,
    { agentId: "last-start-agent", hostId: "intake-host", workspace: "/work/repo" },
    config,
  );
  const onOpenChange = vi.fn();
  await resolveIdentity();
  const { client } = mount(
    <Routes>
      <Route path="/c/conv_lead" element={<p>Lead chat opened</p>} />
      <Route
        path="*"
        element={
          <SidebarDataProvider identityReady={false}>
            <ProjectSettingsDialog
              open
              onOpenChange={onOpenChange}
              projectId={PROJECT_ID}
              projectName="Payments"
            />
          </SidebarDataProvider>
        }
      />
    </Routes>,
  );
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(screen.getByTestId("project-settings-agent")).toHaveTextContent(/last start/i);
  await client.fetchQuery(factoryIdentitiesOptions(PROJECT_ID));
  expect(readProjectLaunchDefaults(PROJECT_ID, config)?.agentId).toBe("last-start-agent");

  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
  fireEvent.click(screen.getByTestId("new-chat-landing-agent-intake-agent"));
  expect(screen.getByTestId("project-settings-agent")).toHaveTextContent(/intake/i);
  fireEvent.click(toggle);

  await waitFor(() => expect(server.enabled).toBe(true));
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(readProjectLaunchDefaults(PROJECT_ID, config)).toBeNull();
  expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toEqual(
    expect.objectContaining({ data: [expect.objectContaining({ is_lead: true })] }),
  );
  expect(onOpenChange).toHaveBeenCalledWith(false);
  expect(await screen.findByText("Lead chat opened")).toBeVisible();
  expect(server.requests).not.toContain(`PATCH ${PROJECT}`);
  expect(server.enabled).toBe(true);
  expect(server.requests).toContain(`POST ${PROJECT}/identities/orchestrator/session`);
});

it("disables Factory in Project settings when its config fails to load", async () => {
  const server = serve();
  server.refuseProjectConfig = true;
  await resolveIdentity();
  mount(
    <SidebarDataProvider identityReady={false}>
      <ProjectSettingsDialog
        open
        onOpenChange={() => undefined}
        projectId={PROJECT_ID}
        projectName="Payments"
      />
    </SidebarDataProvider>,
  );
  await screen.findByTestId("project-settings-load-error");
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(toggle).toBeChecked();

  fireEvent.click(toggle);

  await waitFor(() => expect(toggle).not.toBeChecked());
  await waitFor(() => expect(toggle).toBeDisabled());
  expect(server.enabled).toBe(false);
  expect(server.requests).not.toContain(`PATCH ${PROJECT}`);
  expect(server.calls.filter((call) => call.method === "PUT")).toEqual([
    expect.objectContaining({ path: `${PROJECT}/factory`, body: { enabled: false } }),
  ]);
});

it("clears settings state when the Factory control unmounts", async () => {
  serve({ enabled: true, config: { host_id: "host-1", workspace: "/work/repo" } });
  await resolveIdentity();
  const onEnabledChange = vi.fn();
  const onPendingChange = vi.fn();
  const view = mount(
    <FactoryOptInField
      projectId={PROJECT_ID}
      onEnabledChange={onEnabledChange}
      onPendingChange={onPendingChange}
    />,
  );

  await waitFor(() => expect(onEnabledChange).toHaveBeenCalledWith(true));
  view.unmount();

  expect(onEnabledChange).toHaveBeenLastCalledWith(false);
  expect(onPendingChange).toHaveBeenLastCalledWith(false);
});
function ConnectionsView() {
  return (
    <FactoryConnectionsMenu
      projectId={PROJECT_ID}
      projectName="Payments"
      initialStage={STAGES[0]}
      owner
      slackAvailable
    />
  );
}

async function openSlackConnections() {
  fireEvent.click(await screen.findByRole("button", { name: "Connections" }));
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
      name: "Open",
    }),
  );
  return screen.findByRole("region", { name: "Slack connections" });
}

beforeEach(() => {
  unhandled = [];
  sessionStorage.clear();
  useProjectBoardSearchStore.setState({ query: "" });
});

afterEach(() => {
  cleanup();
  toast.dismiss();
  setOmnigentHostConfig({});
  clients.splice(0).forEach((client) => client.clear());
  clearFactoryDraftsForTests();
  localStorage.removeItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY);
  localStorage.removeItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY);
  vi.unstubAllGlobals();
  vi.useRealTimers();
  expect(unhandled).toEqual([]);
});

const CONNECTIONS_INFO = {
  ...INFO,
  features: { factory: true, session_orchestration: true, automations_v2: true },
  scheduled_task_trigger_headers: true,
  scheduled_task_projects: true,
  scheduled_task_session_modes: true,
  enabled_connections: ["github", "mcp"],
};

function mountBoard() {
  return mount(
    <Routes>
      <Route path="/projects/:projectName" element={<BoardView />} />
    </Routes>,
    "/projects/Payments",
    CONNECTIONS_INFO,
  );
}

async function mountPushBoard(
  flag: boolean,
  betaAvailable: boolean,
  withAgent = false,
  acknowledge = true,
  stageCount = 3,
  kind?: string,
  grouping = false,
) {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(Date.now() + 6 * 60_000);
  const sockets: BoardSocket[] = [];
  class BoardSocket {
    static readonly OPEN = 1;
    readyState = 0;
    onopen: (() => void) | null = null;
    onclose: ((event: CloseEvent) => void) | null = null;
    onmessage: ((event: MessageEvent) => void) | null = null;
    sent: { board?: boolean; tickets?: unknown[] }[] = [];
    constructor() {
      sockets.push(this);
    }
    send(message: string) {
      this.sent.push(JSON.parse(message));
    }
    close() {
      this.readyState = 3;
    }
    open() {
      this.readyState = BoardSocket.OPEN;
      this.onopen?.();
      this.frame({ type: "snapshot", items: [] });
    }
    frame(frame: SessionUpdatesFrame) {
      this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
    }
  }
  vi.stubGlobal("WebSocket", BoardSocket);
  const server = serve({
    push: true,
    betaAvailable,
    headerControls: grouping || kind !== undefined,
  });
  if (kind !== undefined)
    server.ticket.labels = [
      ...server.ticket.labels.filter((label) => label.key !== "kind"),
      { key: "kind", value: kind },
    ];
  server.stages.push({
    id: "review",
    name: "Review",
    instructions: "",
    is_complete: false,
    outcome: null,
  });
  for (let index = 3; index < stageCount; index++) {
    server.stages.push({
      id: `stage-${index}`,
      name: `Stage ${index}`,
      instructions: "",
      is_complete: false,
      outcome: null,
    });
  }
  server.ticket.card_status = {
    observed_at: Date.now() / 1000,
    wait: {
      kind: "person",
      reason: "question",
      responders: [PERSON],
      until: null,
      raised_at: null,
    },
    agents: withAgent
      ? [
          {
            session_id: "linked-session",
            name: "Engineer",
            identity_id: null,
            redacted: false,
            state: "running",
            last_update: Date.now() / 1000,
            raised_ask: false,
            can_respond: false,
          },
        ]
      : [],
    agents_total: withAgent ? 1 : 0,
    agents_total_capped: false,
  };
  await resolveIdentity();
  // Later tests in this file expect a cold server-info cache.
  onTestFinished(resetServerInfoForTests);
  await resolveServerInfo(true);
  const mounted = mount(
    <Routes>
      <Route path="/projects/:projectName" element={<BoardView />} />
    </Routes>,
    `/projects/Payments${kind === undefined ? "" : `?kind=${kind}`}`,
    {
      ...CONNECTIONS_INFO,
      ticket_activity_push: true,
      factory_project_updates: true,
      features: { ...CONNECTIONS_INFO.features, factory_board_push: flag },
    },
  );
  const open = await screen.findByTestId("factory-lane-open");
  await within(open).findByText(server.ticket.title);
  const review = await screen.findByTestId("factory-lane-review");
  if (flag) {
    await waitFor(() => expect(sockets).toHaveLength(1));
    act(() => sockets[0].open());
    expect(sockets[0].sent.at(-1)?.board).toBe(true);
    if (acknowledge)
      act(() =>
        sockets[0].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true }),
      );
  } else expect(sockets).toHaveLength(0);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1100);
  });
  await waitFor(() => expect(mounted.client.isFetching()).toBe(0));
  const boardReads = () =>
    server.calls.filter(
      ({ method, path }) =>
        method === "GET" &&
        [`${PROJECT}/tickets`, `${PROJECT}/tickets/summary`, `${PROJECT}/read-state`].includes(
          path,
        ),
    ).length;
  const detailReads = () =>
    server.calls.filter(
      ({ method, path }) =>
        method === "GET" &&
        path.startsWith(`${PROJECT}/tickets/`) &&
        ![`${PROJECT}/tickets/summary`, `${PROJECT}/tickets/search`].includes(path),
    ).length;
  return { ...mounted, server, sockets, open, review, boardReads, detailReads };
}

it.each([false, true])("board push moves an unopened non-beta card (flag: %s)", async (flag) => {
  const { server, sockets, open, review, boardReads, detailReads, client } = await mountPushBoard(
    flag,
    false,
  );
  expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  expect(screen.queryByTestId("factory-card-status")).toBeNull();
  const before = boardReads();
  const detailsBefore = detailReads();
  server.ticket.stage_id = "review";
  server.ticket.last_position += 1;
  if (flag)
    act(() => {
      const frame = {
        type: "board_ticket_changed",
        project_id: PROJECT_ID,
        tickets: [{ id: TICKET_ID, stage_id: "review" }],
      } as const;
      sockets[0].frame({ ...frame, tickets: [...frame.tickets] });
      sockets[0].frame({ ...frame, tickets: [...frame.tickets] });
    });
  expect(boardReads()).toBe(before);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  if (flag) {
    await within(review).findByText(server.ticket.title);
    expect(within(open).queryByText(server.ticket.title)).toBeNull();
    expect(detailReads() - detailsBefore).toBe(0);
    expect(boardReads() - before).toBe(5);
  } else {
    expect(within(open).getByText(server.ticket.title)).toBeVisible();
    expect(within(review).queryByText(server.ticket.title)).toBeNull();
    expect(boardReads()).toBe(before);
    expect(detailReads()).toBe(detailsBefore);
  }
  if (flag) {
    const done = await screen.findByTestId("factory-lane-done");
    server.ticket.stage_id = "done";
    server.ticket.last_position += 1;
    act(() => {
      for (const stage of ["done", "review"])
        sockets[0].frame({
          type: "board_ticket_changed",
          project_id: PROJECT_ID,
          tickets: [{ id: TICKET_ID, stage_id: stage }],
        });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    await within(done).findByText(server.ticket.title);
    expect(within(review).queryByText(server.ticket.title)).toBeNull();
    expect(screen.getAllByText(server.ticket.title)).toHaveLength(1);
  }
});

it("board push moves an unopened kind-filtered card and updates its stage counts", async () => {
  const { server, sockets, open, review, client } = await mountPushBoard(
    true,
    false,
    false,
    true,
    3,
    "bug",
  );
  expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  expect(screen.getByLabelText("Current route")).toHaveTextContent("kind=bug");
  expect(within(within(open).getByRole("heading")).getByText("1")).toBeVisible();
  expect(within(within(review).getByRole("heading")).getByText("0")).toBeVisible();
  server.ticket.stage_id = "review";
  server.ticket.last_position += 1;
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: [{ id: TICKET_ID, stage_id: "review" }],
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  await within(review).findByText(server.ticket.title);
  expect(within(open).queryByText(server.ticket.title)).toBeNull();
  expect(within(within(open).getByRole("heading")).getByText("0")).toBeVisible();
  expect(within(within(review).getByRole("heading")).getByText("1")).toBeVisible();
});

it("board push moves an unopened kind-grouped card and updates its stage counts", async () => {
  const { server, sockets, client } = await mountPushBoard(
    true,
    false,
    false,
    true,
    3,
    undefined,
    true,
  );
  server.ticket.labels = [{ key: "kind", value: "bug" }];
  fireEvent.pointerDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
    button: 0,
  });
  fireEvent.click(await screen.findByRole("menuitemradio", { name: "Kind" }));
  const lane = within(await screen.findByRole("region", { name: "bug lane" }));
  const open = await lane.findByRole("group", { name: "Open" });
  await within(open).findByText(server.ticket.title);
  expect(within(open).getByText("1", { exact: true })).toBeVisible();
  expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  expect(screen.getByLabelText("Current route")).not.toHaveTextContent("kind=");
  await waitFor(() => expect(client.isFetching()).toBe(0));
  server.ticket.stage_id = "review";
  server.ticket.last_position += 1;
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: [{ id: TICKET_ID, stage_id: "review" }],
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const review = await lane.findByRole("group", { name: "Review" });
  await within(review).findByText(server.ticket.title);
  expect(within(review).getByText("1", { exact: true })).toBeVisible();
  expect(within(open).queryByText(server.ticket.title)).toBeNull();
  expect(within(open).queryByText("1", { exact: true })).toBeNull();
});

it.each([false, true])(
  "board push replaces in-flight lane reads before applying a moved ticket (unseen: %s)",
  async (unseen) => {
    const { server, sockets, open, review, client } = await mountPushBoard(true, false);
    if (unseen) {
      server.lanePages.set("open:", {
        data: [{ ...server.ticket, id: "other-ticket", title: "Another ticket" }],
        next_cursor: "next-open",
      });
      server.lanePages.set("open:next-open", { data: [server.ticket], next_cursor: null });
      await act(() => client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID) }));
      await within(open).findByText("Another ticket");
      expect(within(open).queryByText(server.ticket.title)).toBeNull();
    }
    let release!: () => void;
    server.ticketListGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let old: Promise<void> | undefined;
    if (unseen)
      fireEvent.click(await within(open).findByRole("button", { name: "Show more tickets" }));
    else old = client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    try {
      await waitFor(() => expect(server.ticketListGate).toBeNull());
      if (unseen) expect(server.ticketQueries.at(-1)?.get("after")).toBe("next-open");
      server.ticket.stage_id = "review";
      server.lanePages.clear();
      act(() =>
        sockets[0].frame({
          type: "board_ticket_changed",
          project_id: PROJECT_ID,
          tickets: [{ id: TICKET_ID, stage_id: "review" }],
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      await within(review).findByText(server.ticket.title);
      expect(within(open).queryByText(server.ticket.title)).toBeNull();
    } finally {
      await act(async () => {
        release();
        await old;
      });
    }
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(within(review).getByText(server.ticket.title)).toBeVisible();
    expect(within(open).queryByText(server.ticket.title)).toBeNull();
    expect(screen.getAllByText(server.ticket.title)).toHaveLength(1);
  },
);

it.each([false, true])("board push measures five idle beta minutes (flag: %s)", async (flag) => {
  const { server, sockets, boardReads, detailReads, client } = await mountPushBoard(flag, true);
  const initial = boardReads();
  // Ten 30-second windows in order, each settling before the next.
  const advanceWindow = async () => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    if (flag) act(() => sockets[0].frame({ type: "heartbeat" }));
  };
  await Array.from({ length: 10 }).reduce<Promise<void>>(
    (previous) => previous.then(advanceWindow),
    Promise.resolve(),
  );
  const idleReads = boardReads() - initial;
  expect(idleReads).toBe(flag ? 35 : 70);
  const detailsBefore = detailReads();
  server.ticket.title = "Arrived through board push";
  if (flag)
    act(() =>
      sockets[0].frame({
        type: "board_ticket_changed",
        project_id: PROJECT_ID,
        tickets: [{ id: TICKET_ID, stage_id: "open" }],
      }),
    );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(boardReads() - initial - idleReads).toBe(flag ? 3 : 0);
  expect(detailReads() - detailsBefore).toBe(0);
  if (flag) await screen.findByText("Arrived through board push");
});

it("board push discovers a new ticket without a detail GET", async () => {
  const { server, sockets, review, boardReads, detailReads, client } = await mountPushBoard(
    true,
    false,
  );
  const before = boardReads();
  const details = detailReads();
  server.ticket.id = "new-ticket";
  server.ticket.stage_id = "review";
  server.ticket.title = "New arrival";
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: [{ id: server.ticket.id, stage_id: "review" }],
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  await within(review).findByText("New arrival");
  expect(boardReads() - before).toBe(3);
  expect(detailReads() - details).toBe(0);
});

it("board push treats a deleted ticket as a full refresh", async () => {
  const { server, sockets, boardReads, detailReads, client } = await mountPushBoard(true, false);
  const before = boardReads();
  const details = detailReads();
  const groupKey = [...factoryKeys.boardView(PROJECT_ID, null, {}), "group", "kind"];
  client.setQueryData(groupKey, { groups: [] });
  server.lanePages.set(`${server.ticket.stage_id}:`, { data: [], next_cursor: null });
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: [{ id: server.ticket.id, stage_id: null }],
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryAllByTestId("factory-ticket-card")).toHaveLength(0);
  expect(boardReads() - before).toBe(7);
  expect(detailReads() - details).toBe(0);
  expect(client.getQueryState(groupKey)?.isInvalidated).toBe(true);
});

it.each([5, 6, 50])("board push refreshes a %s-id frame without ticket lookups", async (count) => {
  const { sockets, server, boardReads, detailReads, client } = await mountPushBoard(true, false);
  const before = boardReads();
  const details = detailReads();
  const groupKey = [...factoryKeys.boardView(PROJECT_ID, null, {}), "group", "kind"];
  client.setQueryData(groupKey, { groups: [] });
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: Array.from({ length: count }, (_, index) => ({
        id: `new-${index}`,
        stage_id: server.ticket.stage_id,
      })),
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(boardReads() - before).toBe(count > 5 ? 7 : 3);
  expect(detailReads() - details).toBe(0);
  expect(client.getQueryState(groupKey)?.isInvalidated).toBe(true);
});

it.each([1, 50])("board push refreshes %s changed IDs across 20 paginated lanes", async (count) => {
  const { server, sockets, boardReads, detailReads, client } = await mountPushBoard(
    true,
    false,
    false,
    true,
    20,
  );
  const kindIndex = factoryKeys.boardView(PROJECT_ID, null, {}).length;
  const lanes = client.getQueryCache().findAll({
    queryKey: factoryKeys.board(PROJECT_ID),
    predicate: (query) => query.queryKey[kindIndex] === "lane",
  });
  expect(lanes).toHaveLength(20);
  const changes = Array.from({ length: 50 }, (_, index) => ({
    id: `changed-${index}`,
    stage_id: String(lanes[(index + 1) % lanes.length].queryKey[kindIndex + 1]),
  }));
  const expectedByStage = new Map<string, Ticket[]>();
  for (const [laneIndex, lane] of lanes.entries()) {
    const original = lane.state.data as {
      pages: { tickets: Ticket[]; next_cursor: string | null }[];
      pageParams: unknown[];
    };
    const contained = changes.filter((_, index) => index % lanes.length === laneIndex);
    const pageParams = [null, ...contained.map((change) => change.id), `untouched-${laneIndex}`];
    const pages = [
      original.pages[0],
      ...contained.map((change) => ({
        tickets: [{ ...server.ticket, id: change.id }],
        next_cursor: null as string | null,
      })),
      {
        tickets: [{ ...server.ticket, id: `untouched-${laneIndex}` }],
        next_cursor: null as string | null,
      },
    ].map((lanePage, index) => ({ ...lanePage, next_cursor: pageParams[index + 1] ?? null }));
    const stage = String(lane.queryKey[kindIndex + 1]);
    pages.forEach((lanePage, index) =>
      server.lanePages.set(`${stage}:${pageParams[index] ?? ""}`, {
        data: lanePage.tickets,
        next_cursor: lanePage.next_cursor,
      }),
    );
    client.setQueryData(lane.queryKey, { pages, pageParams });
    expectedByStage.set(
      stage,
      pages.flatMap((lanePage) => lanePage.tickets),
    );
  }
  // Shift membership across page boundaries. Old cursor responses stay in the fake so
  // reusing them would duplicate the moved card and lose the newly shifted cards.
  for (const change of changes.slice(0, count)) {
    for (const [stage, tickets] of expectedByStage) {
      expectedByStage.set(
        stage,
        tickets.filter((ticket) => ticket.id !== change.id),
      );
    }
    expectedByStage.get(change.stage_id)!.unshift({
      ...server.ticket,
      id: change.id,
      stage_id: change.stage_id,
    });
  }
  const affected = new Set(
    changes
      .slice(0, count)
      .flatMap((change, index) => [
        change.stage_id,
        String(lanes[index % lanes.length].queryKey[kindIndex + 1]),
      ]),
  );
  for (const [stage, tickets] of expectedByStage) {
    if (count <= 5 && !affected.has(stage)) continue;
    tickets.forEach((ticket, index) => {
      server.lanePages.set(`${stage}:${index === 0 ? "" : `fresh-${stage}-${index}`}`, {
        data: [ticket],
        next_cursor: index + 1 < tickets.length ? `fresh-${stage}-${index + 1}` : null,
      });
    });
  }
  const before = boardReads();
  const details = detailReads();
  const queries = server.ticketQueries.length;
  const groupKey = [...factoryKeys.boardView(PROJECT_ID, null, {}), "group", "kind"];
  client.setQueryData(groupKey, { groups: [] });
  const otherQueries = client.getQueryCache().findAll({
    queryKey: factoryKeys.board(PROJECT_ID),
    predicate: (query) =>
      query.queryKey[3] !== "read-state" &&
      !["lane", "summary"].includes(String(query.queryKey[kindIndex])),
  });
  const updates = otherQueries.map((query) => query.state.dataUpdatedAt);
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: changes.slice(0, count),
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const expectedPages = [...expectedByStage]
    .filter(([stage]) => count === 50 || affected.has(stage))
    .reduce((total, [, tickets]) => total + tickets.length, 0);
  expect(boardReads() - before).toBe(1 + 2 * expectedPages);
  expect(detailReads() - details).toBe(0);
  const fetched = server.ticketQueries.slice(queries);
  expect(fetched).toHaveLength(expectedPages);
  expect(fetched.filter((query) => query.get("after")?.startsWith("untouched-"))).toHaveLength(0);
  expect(otherQueries.map((query) => query.state.dataUpdatedAt)).toEqual(updates);
  expect(client.getQueryState(groupKey)?.isInvalidated).toBe(true);
  const expectedIds = [...expectedByStage.values()].flatMap((tickets) =>
    tickets.map((ticket) => ticket.id),
  );
  const renderedIds = screen
    .getAllByTestId("factory-ticket-card")
    .map((card) =>
      new URL(card.getAttribute("href")!, "http://example.test").searchParams.get("ticket"),
    );
  expect(renderedIds.sort()).toEqual(expectedIds.sort());
  expect(new Set(renderedIds).size).toBe(renderedIds.length);
  for (const lane of lanes) {
    const stage = String(lane.queryKey[kindIndex + 1]);
    const data = client.getQueryData(lane.queryKey) as { pages: { tickets: Ticket[] }[] };
    expect(data.pages.flatMap((lanePage) => lanePage.tickets.map((ticket) => ticket.id))).toEqual(
      expectedByStage.get(stage)!.map((ticket) => ticket.id),
    );
  }
});

it.each(["no ack", "denied", "wrong project", "socket closed", "watch reset"])(
  "board push keeps the 30-second poll on %s",
  async (failure) => {
    const { sockets, boardReads, client } = await mountPushBoard(
      true,
      true,
      false,
      failure === "socket closed" || failure === "watch reset",
    );
    act(() => {
      if (failure === "denied")
        sockets[0].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: false });
      if (failure === "wrong project")
        sockets[0].frame({ type: "board_subscribed", project_id: "other", active: true });
      if (failure === "watch reset") sockets[0].frame({ type: "ticket_subscriptions_reset" });
      if (failure === "socket closed")
        sockets[0].onclose?.({ code: 1006, reason: "", wasClean: false } as CloseEvent);
    });
    const before = boardReads();
    // Ten 30-second windows in order, each settling before the next.
    const advanceWindow = async () => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      await waitFor(() => expect(client.isFetching()).toBe(0));
      act(() => sockets[0].frame({ type: "heartbeat" }));
    };
    await Array.from({ length: 10 }).reduce<Promise<void>>(
      (previous) => previous.then(advanceWindow),
      Promise.resolve(),
    );
    expect(boardReads() - before).toBe(70);
  },
);

it("board push resumes the 30-second poll after its acknowledgement is revoked", async () => {
  const { sockets, boardReads, client } = await mountPushBoard(true, true);
  const before = boardReads();
  act(() => sockets[0].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: false }));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(boardReads() - before).toBe(7);
});

it.each(["before catch-up", "after catch-up"])(
  "board push skips a hidden tab and reconciles on return (ack %s)",
  async (acknowledgement) => {
    const { sockets, server, boardReads, client } = await mountPushBoard(true, true);
    const visibility = vi.spyOn(document, "visibilityState", "get");
    try {
      const before = boardReads();
      act(() => {
        sockets[0].frame({
          type: "board_ticket_changed",
          project_id: PROJECT_ID,
          tickets: [{ id: TICKET_ID, stage_id: "open" }],
        });
        visibility.mockReturnValue("hidden");
        document.dispatchEvent(new Event("visibilitychange"));
      });
      server.ticket.title = "Changed while hidden";
      act(() =>
        sockets[0].frame({
          type: "board_ticket_changed",
          project_id: PROJECT_ID,
          tickets: [{ id: TICKET_ID, stage_id: "open" }],
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300_000);
      });
      expect(boardReads()).toBe(before);
      act(() => {
        visibility.mockReturnValue("visible");
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await waitFor(() => expect(sockets).toHaveLength(2));
      act(() => {
        sockets[1].open();
        if (acknowledgement === "before catch-up")
          sockets[1].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      await waitFor(() => expect(client.isFetching()).toBe(0));
      await screen.findByText("Changed while hidden");
      expect(boardReads() - before).toBe(7);
      if (acknowledgement === "after catch-up") {
        server.ticket.title = "Changed before subscription";
        act(() =>
          sockets[1].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true }),
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2100);
        });
        await waitFor(() => expect(client.isFetching()).toBe(0));
        await screen.findByText("Changed before subscription");
        expect(boardReads() - before).toBe(14);
      }
    } finally {
      visibility.mockRestore();
    }
  },
);

it("board push skips a hidden board view and reconciles once on return", async () => {
  const { sockets, boardReads, client } = await mountPushBoard(true, true);
  const views = within(screen.getByRole("navigation", { name: "Project views" }));
  fireEvent.click(views.getByRole("link", { name: "Config" }));
  await screen.findByTestId("factory-rules-content");
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const before = boardReads();
  act(() =>
    sockets[0].frame({
      type: "board_ticket_changed",
      project_id: PROJECT_ID,
      tickets: [{ id: TICKET_ID, stage_id: "open" }],
    }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(120_000);
  });
  expect(boardReads()).toBe(before);
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "Project views" })).getByRole("link", {
      name: "Board",
    }),
  );
  await waitFor(() => expect(sockets).toHaveLength(2));
  act(() => {
    sockets[1].open();
    sockets[1].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(boardReads() - before).toBe(7);
});

it("board push reconciles once after reconnect and acknowledgement", async () => {
  const { sockets, boardReads, client } = await mountPushBoard(true, false);
  const before = boardReads();
  act(() => sockets[0].onclose?.({ code: 1006, reason: "", wasClean: false } as CloseEvent));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
  await waitFor(() => expect(sockets).toHaveLength(2));
  act(() => {
    sockets[1].open();
    sockets[1].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true });
    sockets[1].frame({ type: "board_subscribed", project_id: PROJECT_ID, active: true });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2100);
  });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(boardReads() - before).toBe(7);
});

it("board push reacts to already-streamed session changes without adding session watches", async () => {
  let listener: ((frame: SessionUpdatesFrame) => void) | undefined;
  const subscribe = vi.spyOn(sessionUpdatesSocket, "subscribe").mockImplementation((callback) => {
    listener = callback;
    return () => {
      listener = undefined;
    };
  });
  const watches = vi.spyOn(sessionUpdatesSocket, "setWatched");
  try {
    const { server, boardReads, client } = await mountPushBoard(true, true, true);
    const before = boardReads();
    const beforeWatches = watches.mock.calls.length;
    server.ticket.title = "Session finished";
    act(() => listener?.({ type: "changed", items: [{ id: "linked-session", status: "idle" }] }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    await screen.findByText("Session finished");
    expect(boardReads() - before).toBe(3);
    expect(watches).toHaveBeenCalledTimes(beforeWatches);
  } finally {
    cleanup();
    subscribe.mockRestore();
    watches.mockRestore();
  }
});

// A closed menu never reads; every provider shares the same bounded summary.
it.each([
  "owner",
  "shared",
  "factory-off",
  "automations-off",
  "projects-off",
  "orchestration-off",
  "modes-off",
  "shared-capabilities-off",
  "shared-capabilities-off-no-slack",
  "shared-factory-off",
  "shared-details-unavailable",
  "shared-unsupported",
  "shared-resource-missing",
  "unavailable",
  "no-stages",
])("gates Connections requests for %s and leaves a closed menu idle", async (mode) => {
  const server = serve();
  const owner = !mode.startsWith("shared");
  const sharedCapabilitiesOff = mode.startsWith("shared-capabilities-off");
  server.connections = {
    object: "project.connections",
    configured_count: 2,
    configured_count_more: false,
    source_scan_complete: true,
    sources: [{ provider: "jira", automation_count: 1, states: ["active", "paused"] }],
    slack_count: 1,
    slack_count_more: false,
  };
  server.links = [slackLink("channel-link", "C0123ABCD", "project-updates")];
  server.missingLinks = mode === "shared-details-unavailable";
  if (mode === "shared-unsupported") server.connectionsError = "unsupported";
  if (["shared-resource-missing", "unavailable"].includes(mode))
    server.connectionsError = "resource";
  const slackAvailable =
    (mode.endsWith("off") || !owner || mode === "unavailable") &&
    mode !== "shared-capabilities-off-no-slack";
  const view = mount(
    <FactoryConnectionsMenu
      projectId={PROJECT_ID}
      projectName="Payments"
      initialStage={mode === "no-stages" ? undefined : STAGES[0]}
      owner={owner}
      slackAvailable={slackAvailable}
    />,
    ["factory-off", "automations-off"].includes(mode)
      ? projectConnectionPath("Payments", PROJECT_ID, "jira", "connection-1")
      : undefined,
    {
      ...CONNECTIONS_INFO,
      features: {
        ...CONNECTIONS_INFO.features,
        factory: !["factory-off", "shared-factory-off"].includes(mode),
        session_orchestration: !mode.endsWith("orchestration-off") && !sharedCapabilitiesOff,
      },
      automations_enabled: !mode.endsWith("automations-off") && !sharedCapabilitiesOff,
      scheduled_task_projects: !mode.endsWith("projects-off") && !sharedCapabilitiesOff,
      scheduled_task_session_modes: !mode.endsWith("modes-off") && !sharedCapabilitiesOff,
    },
  );
  const reads = () => server.requests.filter((request) => request === `GET ${CONNECTIONS}`);
  expect(reads()).toHaveLength(0);
  expect(server.requests.filter((request) => request.includes("scheduled-tasks"))).toEqual([]);
  if (["factory-off", "automations-off"].includes(mode)) {
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(server.ruleQueries).toHaveLength(0);
    expect(server.requests.filter((request) => request.includes("/slack/links"))).toEqual([]);
  }
  if (mode === "factory-off") {
    expect(screen.queryByRole("button", { name: "Connections" })).toBeNull();
    return;
  }
  const trigger = screen.getByRole("button", { name: "Connections" });
  fireEvent.click(trigger);
  if (mode === "shared-unsupported") {
    expect(
      await screen.findByText(/Connection details aren’t available from this server yet/),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Open" })).toBeNull();
    return;
  }
  if (["shared-resource-missing", "unavailable"].includes(mode)) {
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load connection details. Please retry.",
    );
    if (mode === "unavailable") {
      for (const provider of ["GitHub", "Jira", "Linear", "PagerDuty", "Slack"]) {
        const row = screen.getByRole("region", { name: provider });
        expect(row).toBeVisible();
        expect(within(row).getByRole("button", { name: "Open" })).toBeVisible();
      }
      server.connectionsError = null;
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByText("1 configured · Active, Paused")).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(reads()).toHaveLength(2);
      fireEvent.click(
        within(screen.getByRole("region", { name: "Slack" })).getByRole("button", {
          name: "Open",
        }),
      );
      expect(await screen.findByRole("dialog", { name: "Connections · Slack" })).toBeVisible();
    }
    return;
  }
  const visibleProviders = ["GitHub", "Jira", "Linear", "PagerDuty", "Slack"].filter((provider) =>
    provider === "Slack" ? slackAvailable : !owner || !mode.endsWith("off"),
  );
  await screen.findByRole("region", { name: visibleProviders[0] });
  expect(screen.getAllByRole("region").map((region) => region.getAttribute("aria-label"))).toEqual(
    visibleProviders,
  );
  expect(screen.getAllByRole("button", { name: "Open" })).toHaveLength(visibleProviders.length);
  expect(
    screen.queryByRole("button", {
      name: /Manage channel links|View connections|Set up automation/,
    }),
  ).toBeNull();
  expect(
    screen.queryByText(
      /Your automations|Account settings|Verified account access|Confirmed ticket intake/,
    ),
  ).toBeNull();
  expect(!!screen.queryByText(/read-only for your project role/)).toBe(!owner);
  await waitFor(() => expect(trigger).toHaveTextContent("2"));
  if (mode === "owner") {
    expect(
      within(screen.getByRole("region", { name: "Jira" })).getByText(
        "1 configured · Active, Paused",
      ),
    ).toBeVisible();
  }
  fireEvent.click(trigger);
  fireEvent.click(trigger);
  await screen.findByRole("region", { name: visibleProviders[0] });
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(reads()).toHaveLength(1);
  if (["owner", "shared"].includes(mode)) {
    server.connections.source_scan_complete = false;
    await act(() =>
      view.client.invalidateQueries({ queryKey: factoryKeys.connections(PROJECT_ID) }),
    );
    expect(await screen.findByText("1+ configured · Active, Paused")).toBeVisible();
    expect(screen.getAllByText("Unknown")).toHaveLength(3);
    expect(screen.getByText("More source connections may exist.")).toBeVisible();
  }
  if (mode === "no-stages") {
    fireEvent.click(
      within(screen.getByRole("region", { name: "Jira" })).getByRole("button", { name: "Open" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Connections · Jira" });
    const setup = within(dialog).getByRole("button", { name: "Set up automation" });
    expect(setup).toBeDisabled();
    expect(setup).toHaveAccessibleDescription("Add a project stage before setting up intake.");
  } else if (slackAvailable) {
    fireEvent.click(
      within(await screen.findByRole("region", { name: "Slack" })).getByRole("button", {
        name: "Open",
      }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Connections · Slack" });
    if (server.missingLinks) {
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(
        "Couldn't load connection details. Please retry.",
      );
      server.missingLinks = false;
      fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    }
    expect(await within(dialog).findByText("#project-updates")).toBeVisible();
    fireEvent.click(within(dialog).getByText("Connection details", { exact: true }));
    expect(within(dialog).getByRole("checkbox", { name: "Allow Lead to reply" })).toBeChecked();
    for (const checkbox of within(dialog).getAllByRole("checkbox"))
      expect(checkbox).toHaveProperty("disabled", !owner);
    // The reply group reads nothing beyond what the page already loads.
    expect(new Set(server.requests.filter((request) => request.startsWith("GET ")))).toEqual(
      new Set([`GET ${CONNECTIONS}`, `GET ${PROJECT}/factory`, `GET ${LINKS}`]),
    );
    if (!owner) {
      expect(
        within(dialog).getAllByText("Connection settings are read-only for your project role."),
      ).toHaveLength(1);
      expect(
        within(dialog).queryByRole("button", {
          name: /Pause|Resume|Repair|Disconnect|Link channel|Set up automation/,
        }),
      ).toBeNull();
      expect(within(dialog).queryByRole("link", { name: "Open watcher" })).toBeNull();
    }
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    fireEvent.click(trigger);
    fireEvent.click(
      within(await screen.findByRole("region", { name: "Slack" })).getByRole("button", {
        name: "Open",
      }),
    );
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Connections · Slack" })).getByRole(
        "button",
        { name: "Close" },
      ),
    );
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  }
  if (mode === "shared") {
    view.unmount();
    server.ownedProjects = [];
    server.permissionLevel = LEVEL_READ;
    mount(
      watcherPage(),
      projectConnectionPath(PROJECT_ID, PROJECT_ID, "slack", "channel-link"),
      CONNECTIONS_INFO,
    );
    const direct = await screen.findByRole("dialog", { name: "Connections · Slack" });
    const channel = await within(direct).findByText("#project-updates");
    expect(channel.closest("li")).toHaveAttribute("data-selected", "true");
    expect(
      within(direct).getByText("Connection settings are read-only for your project role."),
    ).toBeVisible();
    expect(
      within(direct).queryByRole("button", { name: /Pause|Resume|Repair|Disconnect|Link channel/ }),
    ).toBeNull();
  }
  expect(server.requests.filter((request) => request.includes("scheduled-tasks"))).toEqual([]);
});

function sourceAutomation(linkBack = false) {
  const prompt = encodeTriggerPrompt(
    {
      source: "jira",
      ...emptyTriggerFields("jira"),
      linkBack,
      linkBackTouched: true,
      instructions: "Triage incoming work.",
      scope: "PAY",
      worker: { placement: "same_host", agentId: null, model: "", effort: "", permissionMode: "" },
    },
    { sessionLink: "https://omni.example.test/c/example" },
  );
  return {
    prompt,
    project_id: PROJECT_ID,
    agent_id: "intake-agent",
    host_id: "intake-host",
    session_mode: "continue",
    owner_user_id: OWNER,
    last_run_at: null,
    last_run_status: null,
    state: "active",
  };
}

async function mountBoardConnections(taskRows: Record<string, unknown>[]) {
  const server = serve();
  server.taskRows = taskRows;
  await resolveIdentity();
  const view = mount(
    <SidebarDataProvider identityReady={false}>
      <BoardView />
    </SidebarDataProvider>,
    "/projects/Payments",
    CONNECTIONS_INFO,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Connections" }));
  return { server, view };
}

it("opens Jira setup from its page without saving", async () => {
  const { server } = await mountBoardConnections([]);
  fireEvent.click(
    within(await screen.findByRole("region", { name: "Jira" })).getByRole("button", {
      name: "Open",
    }),
  );
  const connectionPage = await screen.findByRole("dialog", { name: "Connections · Jira" });
  expect(within(connectionPage).getByRole("link", { name: "Account settings" })).toHaveAttribute(
    "href",
    "/settings/mcp",
  );
  fireEvent.click(within(connectionPage).getByRole("button", { name: "Set up automation" }));
  const dialog = await screen.findByRole("dialog", { name: "New automation" });
  fireEvent.click(within(dialog).getByRole("button", { name: /Advanced settings/ }));
  expect(await within(dialog).findByTestId("task-project-trigger")).toHaveTextContent("Payments");
  expect(server.requests.some((request) => request.startsWith("POST"))).toBe(false);
  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Connections" })).toHaveFocus());
});

it("hands the Connections menu off to Slack channel links and keeps settings free of them", async () => {
  const { view, server } = await mountBoardConnections([
    { ...sourceAutomation(), id: "never", name: "New source" },
  ]);
  // Follow the board entry so a callback alone cannot satisfy this journey.
  expect(server.linkQueries).toHaveLength(0);
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
      name: "Open",
    }),
  );
  const connections = await screen.findByRole("dialog", { name: "Connections · Slack" });
  expect(await within(connections).findByText("Slack connections")).toBeVisible();
  expect(server.linkQueries).toHaveLength(1);
  expect(server.linkQueries[0].get("limit")).toBe("50");
  expect(screen.queryByRole("dialog", { name: "Project settings" })).toBeNull();
  await waitFor(() =>
    expect(screen.queryByRole("heading", { name: "Connections", hidden: true })).toBeNull(),
  );
  fireEvent.keyDown(connections, { key: "Escape" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Connections" })).toHaveFocus());
  const trigger = screen.getByRole("button", { name: "Connections" });
  fireEvent.click(trigger);
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
      name: "Open",
    }),
  );
  const reopened = await screen.findByRole("dialog", { name: "Connections · Slack" });
  expect(within(reopened).getByText("Connections · Slack", { exact: true })).toBeVisible();
  fireEvent.click(within(reopened).getByRole("button", { name: "Close" }));
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  view.unmount();
  const { client: settingsClient, unmount: unmountSettings } = mount(
    <SidebarDataProvider identityReady={false}>
      <ProjectSettingsDialog
        open
        onOpenChange={() => undefined}
        projectId={PROJECT_ID}
        projectName="Payments"
      />
    </SidebarDataProvider>,
  );
  const settings = await screen.findByRole("dialog", { name: "Project settings" });
  await within(settings).findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(settingsClient.isFetching()).toBe(0));
  expect(within(settings).queryByText("Slack channels")).toBeNull();
  unmountSettings();
});

// Source-comment consent crosses saved headers, legacy prompts and the real HTTP PATCH.
it.each([
  ["opt-out", true, true, true, "linear", false],
  ["opt-out", false, true, true, "linear", false],
  ["opt-in", false, true, true, "google_calendar", false],
  ["untouched default", false, true, true, "jira", true],
  ["untouched default", false, false, false, "jira", true],
  ["untouched default", true, true, false, "jira", true],
] as const)(
  "keeps source-comment choices and untouched defaults through edit and save (%s, Factory=%s, headers=%s, saved header=%s, destination=%s)",
  async (choice, factory, headers, savedHeader, next, linkBack) => {
    const server = serve();
    await resolveIdentity();
    const automation = sourceAutomation(choice === "opt-in");
    // Older calendar tasks leave the source-comment choice at its destination's default.
    if (choice === "untouched default") {
      automation.prompt = encodeTriggerPrompt(
        {
          source: "google_calendar",
          ...emptyTriggerFields("google_calendar"),
          scope: "primary",
          instructions: "Triage incoming work.",
          worker: {
            placement: "same_host",
            agentId: null,
            model: "",
            effort: "",
            permissionMode: "",
          },
        },
        { sessionLink: "https://omni.example.test/c/example" },
      );
    }
    server.taskRows = [{ ...automation, id: "consent", name: "Source consent" }];
    const task = (await listScheduledTasks())[0];
    mount(
      <SidebarDataProvider identityReady={false}>
        <CreateScheduledTaskDialog
          open
          onOpenChange={() => undefined}
          editingTask={{
            ...task,
            prompt: savedHeader ? task.prompt : stripTriggerHeader(task.prompt),
          }}
        />
      </SidebarDataProvider>,
      undefined,
      {
        ...CONNECTIONS_INFO,
        scheduled_task_trigger_headers: headers,
        factory_available: factory,
        features: { ...CONNECTIONS_INFO.features, factory },
      },
    );
    await waitFor(() => expect(screen.getByLabelText("Automation title")).toHaveValue(task.name));
    fireEvent.click(screen.getByTestId("task-trigger-type"));
    fireEvent.click(await screen.findByTestId(`task-trigger-type-${next}`));
    fireEvent.change(screen.getByTestId("task-trigger-scope"), { target: { value: "PAY" } });
    expect(screen.getByTestId("task-trigger-link-back")).toHaveAttribute(
      "aria-checked",
      String(linkBack),
    );
    const update = screen.getByTestId("create-scheduled-task-submit");
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await waitFor(() => expect(server.taskEdits).toHaveLength(1));
    const updatedPrompt = String(server.taskEdits[0].prompt);
    if (headers) {
      expect(decodeTriggerPrompt(updatedPrompt)?.source).toBe(next);
      expect(decodeTriggerPrompt(updatedPrompt)?.linkBack).toBe(linkBack);
    } else {
      expect(decodeTriggerPrompt(updatedPrompt)).toBeNull();
      expect(updatedPrompt).toContain(triggerServiceName(next));
    }
    if (linkBack) expect(updatedPrompt).toContain("Post each pending link-back");
    else expect(updatedPrompt).not.toContain("Post each pending link-back");
  },
);

// The real save must retain intake instructions and consent without changing ordinary trigger defaults.
it.each([
  ["jira", false, false],
  ["jira", false, true],
  ["linear", false, false],
  ["github", false, false],
  ["pagerduty", false, false],
  ["github", true, false],
  ["github", true, "google_calendar"],
  ["ordinary", false, false],
] as const)(
  "saves the %s intake journey with link-back opt-in %s and provider switch %s",
  async (source, optIn, switchProvider) => {
    const server = serve();
    await resolveIdentity();
    const ordinary = source === "ordinary";
    const initialProvider = ordinary ? "jira" : source;
    const provider = switchProvider === true ? "linear" : switchProvider || initialProvider;
    mount(
      <SidebarDataProvider identityReady={false}>
        {ordinary ? (
          <CreateScheduledTaskDialog
            open
            onOpenChange={() => undefined}
            initialTrigger="jira"
            initialName="Ignored ordinary name"
            initialPrompt="Ignored ordinary instructions"
          />
        ) : (
          <FactoryConnectionsMenu
            projectId={PROJECT_ID}
            projectName="Payments"
            initialStage={STAGES[0]}
            owner
          />
        )}
      </SidebarDataProvider>,
      undefined,
      CONNECTIONS_INFO,
    );
    if (!ordinary) {
      fireEvent.click(screen.getByRole("button", { name: "Connections" }));
      fireEvent.click(
        within(
          await screen.findByRole("region", { name: triggerServiceName(initialProvider) }),
        ).getByRole("button", { name: "Open" }),
      );
      fireEvent.click(
        within(
          await screen.findByRole("dialog", {
            name: `Connections · ${triggerServiceName(initialProvider)}`,
          }),
        ).getByRole("button", { name: "Set up automation" }),
      );
    }
    await screen.findByRole("dialog");
    await waitFor(() =>
      expect(screen.getByLabelText("Automation title")).toHaveValue(
        ordinary
          ? TRIGGER_TEMPLATES.jira.name
          : `${triggerServiceName(initialProvider)} intake for Payments`,
      ),
    );
    expect(screen.getByTestId("task-trigger-link-back")).toHaveAttribute(
      "data-state",
      ordinary ? "checked" : "unchecked",
    );
    if (optIn) fireEvent.click(screen.getByTestId("task-trigger-link-back"));
    let savedName = ordinary
      ? TRIGGER_TEMPLATES.jira.name
      : `${triggerServiceName(provider)} intake for Payments`;
    if (switchProvider) {
      fireEvent.click(screen.getByTestId("task-trigger-type"));
      fireEvent.click(await screen.findByTestId(`task-trigger-type-${provider}`));
      expect(screen.getByLabelText("Automation title")).toHaveValue(savedName);
      if (switchProvider === true) {
        savedName = "Triage the queue";
        fireEvent.change(screen.getByLabelText("Automation title"), {
          target: { value: savedName },
        });
        fireEvent.click(screen.getByTestId("task-trigger-type"));
        fireEvent.click(screen.getByTestId("task-trigger-type-pagerduty"));
        expect(screen.getByLabelText("Automation title")).toHaveValue(savedName);
        const otherName = "Page the response team";
        fireEvent.change(screen.getByLabelText("Automation title"), {
          target: { value: otherName },
        });
        for (const [next, title] of [
          [provider, savedName],
          ["pagerduty", otherName],
          [provider, savedName],
        ]) {
          fireEvent.click(screen.getByTestId("task-trigger-type"));
          fireEvent.click(screen.getByTestId(`task-trigger-type-${next}`));
          expect(screen.getByLabelText("Automation title")).toHaveValue(title);
        }
      }
    }
    fireEvent.change(screen.getByTestId("task-trigger-scope"), {
      target: { value: provider === "github" ? "example/repo" : "PAY" },
    });
    if (ordinary) {
      expect(screen.getByTestId("task-trigger-instructions")).toHaveValue("");
      fireEvent.change(screen.getByTestId("task-trigger-instructions"), {
        target: { value: "Ordinary instructions" },
      });
    }
    const save = screen.getByTestId("create-scheduled-task-submit");
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() => expect(server.taskCreates).toHaveLength(1));
    const body = server.taskCreates[0];
    expect(body.name).toBe(savedName);
    expect(body.project_id).toBe(ordinary ? undefined : PROJECT_ID);
    const saved = decodeTriggerPrompt(String(body.prompt));
    expect(saved?.source).toBe(provider);
    expect(saved?.linkBackTouched).toBe(
      ordinary || provider === "google_calendar" ? undefined : true,
    );
    expect(saved?.linkBack).toBe((ordinary || optIn) && provider !== "google_calendar");
    expect(String(body.prompt).includes("Post each pending link-back")).toBe(
      (ordinary || optIn) && provider !== "google_calendar",
    );
    if (ordinary) expect(saved?.instructions).toBe("Ordinary instructions");
    else {
      expect(saved?.instructions).toContain("external_ref");
      expect(saved?.instructions).toContain("Do not change the source item's status");
      expect(saved?.instructions).toContain(`project_id "${PROJECT_ID}"`);
      expect(saved?.instructions).toContain('stage_id "open"');
      expect(saved?.instructions).toContain("comment on that Factory ticket");
    }
  },
);

describe("Ticket priority", () => {
  it.each([
    "selected card",
    "panel content",
    "page body",
    "expanded panel",
    "narrow layout",
  ] as const)("opens priority from %s inside the real board", async (origin) => {
    const server = serve();
    server.ticket.priority = 0;
    const user = userEvent.setup();
    if (origin === "narrow layout") {
      vi.stubGlobal("matchMedia", (query: string) => ({
        matches: query.startsWith("(max-width:"),
        addEventListener() {},
        removeEventListener() {},
      }));
    }
    mountBoard();
    const card = await screen.findByRole("link", { name: server.ticket.title });
    if (origin === "narrow layout") {
      for (let tabs = 0; tabs < 100 && document.activeElement !== card; tabs++) {
        // eslint-disable-next-line no-await-in-loop -- Each Tab waits for the preceding focus change.
        await user.tab();
      }
      expect(card).toHaveFocus();
      await user.keyboard("{Enter}");
    } else {
      await user.click(card);
    }
    const panel = await screen.findByTestId("factory-ticket-panel");
    await within(panel).findByRole("combobox", { name: "Priority" });
    expect(panel.closest("[data-escape-owner]")).not.toBeNull();
    expect(card).toHaveAttribute("aria-current", "true");
    if (origin === "narrow layout") {
      const aside = screen.getByRole("complementary", { name: "Ticket" });
      expect(aside).toContainElement(panel);
      expect(aside).toHaveAttribute("tabindex", "-1");
      expect(aside).toHaveFocus();
    } else {
      expect(card).toHaveFocus();
    }

    if (origin === "panel content") {
      await user.click(within(panel).getByText("Updated", { exact: true }));
      expect(panel).toHaveFocus();
    } else if (origin === "page body") {
      card.blur();
      expect(document.body).toHaveFocus();
    } else if (origin === "expanded panel") {
      await user.click(within(panel).getByRole("button", { name: "Expand ticket" }));
      expect(within(panel).getByRole("button", { name: "Restore ticket panel" })).toHaveFocus();
    }

    if (origin === "selected card") {
      card.setAttribute("data-ticket-id", "another-ticket");
      await user.keyboard("p");
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(
        server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET),
      ).toEqual([]);
      card.setAttribute("data-ticket-id", TICKET_ID);
    }
    await user.keyboard("p");
    const listbox = await screen.findByRole("listbox");
    expect(document.activeElement?.closest('[role="listbox"]')).toBe(listbox);
    if (origin === "selected card") {
      expect(card).not.toHaveAccessibleDescription(/Priority:/);
      await user.click(screen.getByRole("option", { name: "High" }));
      await waitFor(() =>
        expect(within(panel).getByRole("combobox", { name: "Priority" })).toHaveTextContent("High"),
      );
      await waitFor(() => expect(card).toHaveAccessibleDescription(/Priority: High/));
      expect(
        server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET),
      ).toEqual([expect.objectContaining({ body: { priority: 2 } })]);
    }
  });

  it.each(["ticket popover", "board menu"] as const)(
    "leaves P to an open %s even when focus returns to the page body",
    async (surface) => {
      const server = serve({ headerControls: true });
      server.ticket.priority = 0;
      const user = userEvent.setup();
      mountBoard();
      await user.click(await screen.findByRole("link", { name: server.ticket.title }));
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByRole("combobox", { name: "Priority" });
      await user.click(
        screen.getByRole("button", {
          name: surface === "ticket popover" ? "Add or remove labels" : "Group tickets into lanes",
        }),
      );
      const content =
        surface === "ticket popover"
          ? await screen.findByRole("textbox", { name: "Key" })
          : await screen.findByRole("menu");
      (document.activeElement as HTMLElement).blur();
      expect(document.body).toHaveFocus();
      await user.keyboard("p");
      expect(content).toBeVisible();
      expect(screen.queryByRole("listbox")).toBeNull();
    },
  );

  it.each(["Stage", "Assignee"] as const)(
    "leaves P to the open %s Select, including from the page body",
    async (name) => {
      const server = serve();
      server.ticket.priority = 0;
      mount(<TicketView />);
      const priority = await screen.findByRole("combobox", { name: "Priority" });
      await userEvent.click(screen.getByRole("combobox", { name }));
      const listbox = await screen.findByRole("listbox");
      expect(document.activeElement?.closest('[role="listbox"]')).toBe(listbox);
      await userEvent.keyboard("p");
      expect(listbox).toBeVisible();
      (document.activeElement as HTMLElement).blur();
      expect(document.body).toHaveFocus();
      await userEvent.keyboard("p");
      expect(listbox).toBeVisible();
      expect(priority).toHaveAttribute("aria-expanded", "false");
      expect(screen.getAllByRole("listbox")).toEqual([listbox]);
      expect(
        server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET),
      ).toEqual([]);
    },
  );

  it("leaves P to a generic sibling Escape owner beside the ticket", async () => {
    const server = serve();
    server.ticket.priority = 0;
    const user = userEvent.setup();
    mountBoard();
    const card = await screen.findByRole("link", { name: server.ticket.title });
    await user.click(card);
    const panel = await screen.findByTestId("factory-ticket-panel");
    await within(panel).findByRole("combobox", { name: "Priority" });
    const ticketAside = panel.closest("[data-escape-owner]")!;
    // A synthetic sibling pins the defensive Escape-owner boundary.
    const siblingAside = document.createElement("aside");
    siblingAside.setAttribute("aria-label", "Sibling surface");
    siblingAside.setAttribute("data-escape-owner", "");
    ticketAside.parentElement!.appendChild(siblingAside);
    expect(ticketAside).not.toContainElement(siblingAside);
    expect(card).toHaveFocus();
    await user.keyboard("p");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
    siblingAside.remove();
  });

  it.each(["input", "textarea"] as const)(
    "types P in a focused panel %s without opening priority",
    async (kind) => {
      const server = serve();
      server.ticket.priority = 0;
      const user = userEvent.setup();
      mountBoard();
      await user.click(await screen.findByRole("link", { name: server.ticket.title }));
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByRole("combobox", { name: "Priority" });
      if (kind === "input")
        await user.click(within(panel).getByRole("button", { name: "Edit title" }));
      const field = within(panel).getByRole<HTMLInputElement | HTMLTextAreaElement>("textbox", {
        name: kind === "input" ? "Title" : "Comment",
      });
      expect(field.tagName.toLowerCase()).toBe(kind);
      const before = field.value;
      await user.click(field);
      await user.keyboard("{End}p");
      expect(field).toHaveFocus();
      expect(field).toHaveValue(`${before}p`);
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(
        server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET),
      ).toEqual([]);
    },
  );

  it("returns focus to the trigger after Escape closes the picker without writing", async () => {
    const server = serve();
    server.ticket.priority = 2;
    mount(<TicketView />);
    const trigger = await screen.findByRole("combobox", { name: "Priority" });
    await userEvent.click(trigger);
    const listbox = await screen.findByRole("listbox");
    const focusedOption = document.activeElement;
    expect(focusedOption?.closest('[role="listbox"]')).toBe(listbox);
    await userEvent.keyboard("5");
    expect(listbox).toBeVisible();
    expect(focusedOption).toHaveFocus();
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveAccessibleName("Priority");
    expect(trigger).toHaveTextContent("High");
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
  });

  it.each([
    [0, "No priority"],
    [1, "Urgent"],
    [2, "High"],
    [3, "Medium"],
    [4, "Low"],
  ] as const)("saves numeric priority %s from the focused option once", async (priority, name) => {
    const server = serve();
    server.ticket.priority = priority === 0 ? 2 : 0;
    const view = mount(<TicketView />);
    const currentName = priority === 0 ? "High" : "No priority";
    fireEvent.click(await screen.findByRole("combobox", { name: "Priority" }));
    const listbox = await screen.findByRole("listbox");
    expect(document.activeElement?.closest('[role="listbox"]')).toBe(listbox);
    const rows = within(listbox).getAllByRole("option");
    const names = ["No priority", "Urgent", "High", "Medium", "Low"];
    expect(rows).toHaveLength(names.length);
    for (const [index, label] of names.entries()) {
      expect(rows[index]).toHaveAccessibleName(label);
      expect(rows[index]).toHaveAttribute("aria-selected", String(label === currentName));
      expect(rows[index]).toHaveAttribute("aria-keyshortcuts", String(index));
    }
    await userEvent.keyboard(String(priority));
    const trigger = screen.getByRole("combobox", { name: "Priority" });
    await waitFor(() => expect(trigger).toHaveTextContent(name));
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(server.ticket.priority).toBe(priority);
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual([
      expect.objectContaining({ body: { priority } }),
    ]);
    expect(
      view.client.getQueryData<Ticket>(factoryKeys.ticket(PROJECT_ID, TICKET_ID))?.priority,
    ).toBe(priority);
  });

  it("keeps Select typeahead and arrow navigation without writing when the current level is re-picked", async () => {
    const server = serve();
    server.ticket.priority = 2;
    mount(<TicketView />);
    const trigger = await screen.findByRole("combobox", { name: "Priority" });
    await userEvent.click(trigger);
    const high = await screen.findByRole("option", { name: "High" });
    expect(high).toHaveFocus();
    await userEvent.keyboard("l");
    await waitFor(() => expect(screen.getByRole("option", { name: "Low" })).toHaveFocus());
    await userEvent.keyboard("{ArrowUp}");
    await waitFor(() => expect(screen.getByRole("option", { name: "Medium" })).toHaveFocus());
    await userEvent.keyboard("2");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveTextContent("High");
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
    await userEvent.click(trigger);
    await userEvent.click(await screen.findByRole("option", { name: "High" }));
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
  });

  it("disables pending writes and keeps the saved value through refusals and refreshes", async () => {
    const server = serve();
    server.ticket.priority = 0;
    const view = mount(<TicketView />);
    await screen.findByRole("combobox", { name: "Priority" });
    fireEvent.keyDown(document.body, { key: "p" });
    const urgent = await screen.findByRole("option", { name: "Urgent" });
    server.refuseEdit = true;
    fireEvent.click(urgent);
    expect(await screen.findByRole("alert")).toHaveTextContent("Edit refused");
    expect(screen.getByRole("combobox", { name: "Priority" })).toBeVisible();
    server.refuseEdit = false;
    let release!: () => void;
    server.editGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const trigger = screen.getByRole("combobox", { name: "Priority" });
    fireEvent.click(trigger);
    await screen.findByRole("listbox");
    await userEvent.keyboard("1");
    await waitFor(() => expect(trigger).toBeDisabled());
    fireEvent.keyDown(document.body, { key: "p" });
    await userEvent.keyboard("{Enter}");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(server.ticket.priority).toBe(0);
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual([
      expect.objectContaining({ body: { priority: 1 } }),
      expect.objectContaining({ body: { priority: 1 } }),
    ]);
    let releaseRefresh!: () => void;
    server.ticketReadGate = new Promise<void>((resolve) => {
      releaseRefresh = resolve;
    });
    release();
    await waitFor(() => expect(server.ticketReadGate).toBeNull());
    await waitFor(() => expect(trigger).not.toBeDisabled());
    expect(server.ticket.priority).toBe(1);
    expect(trigger).toHaveAccessibleName("Priority");
    expect(trigger).toHaveTextContent("No priority");
    await userEvent.click(trigger);
    await screen.findByRole("listbox");
    await userEvent.keyboard("2");
    await waitFor(() => expect(server.ticket.priority).toBe(2));
    releaseRefresh();
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(screen.getByRole("combobox", { name: "Priority" })).toHaveTextContent("High");
    expect(
      view.client.getQueryData<Ticket>(factoryKeys.ticket(PROJECT_ID, TICKET_ID))?.priority,
    ).toBe(2);
  });

  it("hides an unknown priority in the panel and ignores its shortcut", async () => {
    const priority = 5;
    const server = serve();
    server.ticket.priority = priority;
    mount(<TicketView />);
    const panel = await screen.findByRole("region", { name: server.ticket.title });
    expect(within(panel).queryByText("Priority")).toBeNull();
    expect(within(panel).queryByRole("combobox", { name: "Priority" })).toBeNull();
    fireEvent.keyDown(document.body, { key: "p" });
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(server.ticket.priority).toBe(priority);
  });

  it("announces priority once for readers", async () => {
    const server = serve();
    server.ticket.priority = 2;
    server.permissionLevel = LEVEL_READ;
    const user = userEvent.setup();
    mountBoard();
    const card = await screen.findByRole("link", { name: server.ticket.title });
    await user.click(card);
    const panel = await screen.findByTestId("factory-ticket-panel");
    const chip = await within(panel).findByText("High");
    expect(chip).toBeVisible();
    expect(chip.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
    expect(within(chip).queryByRole("img")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Priority" })).toBeNull();
    expect(card).toHaveAttribute("aria-current", "true");
    expect(card).toHaveFocus();
    await user.keyboard("p");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
  });

  it("hides the priority chip and shortcut for older servers", async () => {
    const server = serve();
    delete server.ticket.priority;
    mount(<TicketView />);
    const panel = await screen.findByRole("region", { name: server.ticket.title });
    expect(within(panel).queryByText("Priority")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Priority" })).toBeNull();
    fireEvent.keyDown(document.body, { key: "p" });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("keeps the picker closed when ticket activity resumes", async () => {
    const server = serve();
    server.ticket.priority = 2;
    let setPaused!: (paused: boolean) => void;
    function PausableTicket() {
      const [paused, updatePaused] = useState(false);
      setPaused = updatePaused;
      return <TicketView activityPaused={paused} />;
    }
    mount(<PausableTicket />);
    fireEvent.click(await screen.findByRole("combobox", { name: "Priority" }));
    await screen.findByRole("listbox");
    act(() => setPaused(true));
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(screen.getByRole("combobox", { name: "Priority" })).toBeDisabled();
    act(() => setPaused(false));
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.click(screen.getByRole("combobox", { name: "Priority" }));
    expect(await screen.findByRole("listbox")).toBeVisible();
    expect(server.calls.filter((call) => call.method === "PATCH" && call.path === TICKET)).toEqual(
      [],
    );
  });

  it("ignores modifiers, repeats and composition and removes the shortcut on unmount", async () => {
    const server = serve();
    server.ticket.priority = 0;
    const view = mount(<TicketView />);
    await screen.findByRole("combobox", { name: "Priority" });
    const panel = screen.getByTestId("factory-ticket-panel");
    for (const props of [
      { ctrlKey: true },
      { metaKey: true },
      { altKey: true },
      { shiftKey: true },
      { repeat: true },
      { isComposing: true },
      { keyCode: 229 },
    ]) {
      fireEvent.keyDown(panel, { key: "p", ...props });
      expect(screen.queryByRole("listbox")).toBeNull();
    }
    view.unmount();
    expect(fireEvent.keyDown(document.body, { key: "p" })).toBe(true);
  });
});

/** Independent section requests start while the ticket response is still pending. */
it.each([true, false])(
  "loads ticket sections in parallel (newest first: %s)",
  async (newestFirst) => {
    const server = serve();
    let finishTicket!: () => void;
    server.ticketReadGate = new Promise<void>((resolve) => {
      finishTicket = resolve;
    });
    const view = mount(
      <TicketView />,
      undefined,
      {
        ...INFO,
        factory_ticket_events_newest_first: newestFirst,
      },
      APP_QUERY_DEFAULTS,
    );
    try {
      await waitFor(() => {
        for (const section of ["events", "attachments", "pull-requests"])
          expect(
            server.requests.filter((request) => request === `GET ${TICKET}/${section}`),
          ).toHaveLength(1);
        expect(view.client.isFetching()).toBe(1);
      });
      expect(screen.getByLabelText("Loading ticket")).toBeVisible();
      expect(screen.queryByRole("region", { name: "Activity" })).toBeNull();
      expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
      expect(server.ticketResponseRequestCount).toBe(0);
      expect(
        server.requests.filter((request) => request === `GET ${TICKET}/sessions`),
      ).toHaveLength(0);
      expect(server.eventQueries).toHaveLength(1);
      expect(server.eventQueries[0].get("newest_first")).toBe(newestFirst ? "true" : null);
      expect(server.eventQueries[0].get("after")).toBeNull();
    } finally {
      await act(async () => finishTicket());
    }
  },
);

/** Activity waits while paused or deep-linked, then prefetches once that condition clears. */
it.each(["paused", "deep link"])("starts Activity only after clearing %s", async (mode) => {
  const server = serve();
  let finishTicket!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    finishTicket = resolve;
  });
  function ActivityView() {
    const [paused, setPaused] = useState(mode === "paused");
    return (
      <>
        {mode === "paused" ? (
          <button type="button" onClick={() => setPaused(false)}>
            Resume activity
          </button>
        ) : (
          <Link to={`?ticket=${TICKET_ID}`}>Latest activity</Link>
        )}
        <TicketView activityPaused={paused} />
      </>
    );
  }
  mount(
    <ActivityView />,
    `/projects/Payments?ticket=${TICKET_ID}${mode === "deep link" ? "&event=0" : ""}`,
    INFO,
    APP_QUERY_DEFAULTS,
  );
  try {
    await waitFor(() => expect(server.requests).toContain(`GET ${TICKET}`));
    expect(server.eventQueries).toHaveLength(0);
    expect(screen.getByLabelText("Loading ticket")).toBeVisible();
    fireEvent.click(
      screen.getByRole(mode === "paused" ? "button" : "link", {
        name: mode === "paused" ? "Resume activity" : "Latest activity",
      }),
    );
    await waitFor(() => expect(server.eventQueries).toHaveLength(1));
    expect(server.ticketResponseRequestCount).toBe(0);
  } finally {
    await act(async () => finishTicket());
  }
});

/** Prefetched sections reuse their reads while the roster still waits for the ticket. */
it("renders ticket sections from cache with one request per resource", async () => {
  const server = serve();
  server.outputs.push({ url: PR });
  server.sessions.push({ session_id: "linked-session", involvement: "Investigates the redirect" });
  server.attachments.push({
    event_id: "attachment-event",
    position: 0,
    user_id: OWNER,
    session_id: null,
    created_at: 1_700_000_000,
    output: { file_id: "removed-file", filename: "redirect-notes.txt" },
    file: null,
  });
  await resolveIdentity();
  server.requests.length = 0;
  let finishTicket!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    finishTicket = resolve;
  });
  const view = mount(<TicketView />, undefined, INFO, APP_QUERY_DEFAULTS);
  try {
    await waitFor(() => expect(view.client.isFetching()).toBe(1));
  } finally {
    await act(async () => finishTicket());
  }
  expect(await screen.findByText("Initial report")).toBeVisible();
  expect(await screen.findByText(/redirect-notes.txt — File no longer available/)).toBeVisible();
  expect(await screen.findByText("Investigates the redirect")).toBeVisible();
  expect(await screen.findByRole("link", { name: /#7/ })).toHaveAttribute("href", PR);
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  for (const section of ["events", "attachments", "sessions", "pull-requests", "sign-offs"])
    expect(
      server.requests.filter((request) => request === `GET ${TICKET}/${section}`),
    ).toHaveLength(1);
  const activityIndex = server.requests.indexOf(`GET ${TICKET}/events`);
  const waves = activityIndex < server.ticketResponseRequestCount ? 1 : 2;
  const secondWave = server.requests.slice(server.ticketResponseRequestCount);
  expect(server.requests).toHaveLength(9);
  expect(waves).toBe(1);
  expect(secondWave).toEqual([
    `GET ${TICKET}/sessions`,
    `GET ${TICKET}/pull-requests/status`,
    `GET ${TICKET}/sign-offs`,
    `POST ${TICKET}/seen`,
  ]);
});

/** A settled prefetch serves the first mount even when stale, but reopening refreshes it. */
it("reuses settled section reads with zero stale time and refreshes them on reopen", async () => {
  const server = serve();
  server.outputs.push({ url: PR });
  let finishTicket!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    finishTicket = resolve;
  });
  function ToggleTicket() {
    const [open, setOpen] = useState(true);
    return (
      <>
        <button type="button" onClick={() => setOpen(!open)}>
          {open ? "Hide ticket" : "Show ticket"}
        </button>
        {open && <TicketView />}
      </>
    );
  }
  const view = mount(<ToggleTicket />, undefined, INFO, {
    ...APP_QUERY_DEFAULTS,
    staleTime: 0,
  });
  const sectionKeys = [
    factoryKeys.ticketAttachments(PROJECT_ID, TICKET_ID),
    factoryKeys.ticketPullRequests(PROJECT_ID, TICKET_ID),
    [...factoryKeys.ticket(PROJECT_ID, TICKET_ID), "events", true],
  ];
  try {
    await waitFor(() => {
      for (const queryKey of sectionKeys)
        expect(view.client.getQueryState(queryKey)?.status).toBe("success");
    });
    expect(screen.getByLabelText("Loading ticket")).toBeVisible();
  } finally {
    await act(async () => finishTicket());
  }
  expect(await screen.findByText("Initial report")).toBeVisible();
  expect(await screen.findByRole("link", { name: /#7/ })).toHaveAttribute("href", PR);
  expect(await screen.findByText("No attachments loaded.")).toBeVisible();
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  for (const section of ["attachments", "pull-requests", "events"])
    expect
      .soft(server.requests.filter((request) => request === `GET ${TICKET}/${section}`))
      .toHaveLength(1);

  fireEvent.click(screen.getByRole("button", { name: "Hide ticket" }));
  // Age the cache explicitly so reopening cannot accidentally reuse a fresh result.
  for (const queryKey of sectionKeys)
    view.client.setQueryData(queryKey, view.client.getQueryData(queryKey), {
      updatedAt: Date.now() - 60_000,
    });
  server.events.push(comment(1, "Updated report"));
  server.ticket.last_position = 1;
  fireEvent.click(screen.getByRole("button", { name: "Show ticket" }));
  expect(await screen.findByText("Updated report")).toBeVisible();
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  for (const section of ["attachments", "pull-requests", "events"])
    expect
      .soft(server.requests.filter((request) => request === `GET ${TICKET}/${section}`))
      .toHaveLength(2);
});

/** A fast refusal is already the opening's attempt, even without cached data. */
it("does not repeat settled attachment and pull request refusals on mount", async () => {
  const server = serve();
  server.sectionStatuses[`${TICKET}/attachments`] = 404;
  server.sectionStatuses[`${TICKET}/pull-requests`] = 403;
  server.eventStatus = 403;
  let finishTicket!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    finishTicket = resolve;
  });
  const view = mount(<TicketView />, undefined, INFO, APP_QUERY_DEFAULTS);
  try {
    await waitFor(() => {
      for (const queryKey of [
        factoryKeys.ticketAttachments(PROJECT_ID, TICKET_ID),
        factoryKeys.ticketPullRequests(PROJECT_ID, TICKET_ID),
        [...factoryKeys.ticket(PROJECT_ID, TICKET_ID), "events", true],
      ])
        expect(view.client.getQueryState(queryKey)?.status).toBe("error");
    });
    expect(screen.getByLabelText("Loading ticket")).toBeVisible();
  } finally {
    await act(async () => finishTicket());
  }
  expect(await screen.findByText("Couldn’t load pull requests.")).toBeVisible();
  expect(await screen.findByText("Couldn’t load activity.")).toBeVisible();
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  const attachments = screen.getByRole("region", { name: "Attachments" });
  expect(within(attachments).getByRole("alert")).toHaveTextContent("Section unavailable");
  expect(within(attachments).getByRole("button", { name: "Retry attachments" })).toBeEnabled();
  for (const section of ["attachments", "pull-requests", "events"])
    expect
      .soft(server.requests.filter((request) => request === `GET ${TICKET}/${section}`))
      .toHaveLength(1);
});

/** Refused section reads are not retried and stay hidden behind the ticket's error layout. */
it.each([401, 403, 404])(
  "keeps section errors hidden for a refused ticket (%s)",
  async (status) => {
    const server = serve();
    server.ticketStatus = status;
    server.sectionStatus = status;
    const view = mount(<TicketView />, undefined, INFO, {
      ...APP_QUERY_DEFAULTS,
      retryDelay: 0,
    });
    expect(await screen.findByText("Couldn’t load this ticket.")).toBeVisible();
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.queryByLabelText("Loading ticket")).toBeNull();
    expect(screen.queryByText("Section unavailable")).toBeNull();
    expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Roles and sessions" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Activity" })).toBeNull();
    for (const section of ["events", "attachments", "pull-requests"])
      expect(
        server.requests.filter((request) => request === `GET ${TICKET}/${section}`),
      ).toHaveLength(1);
    expect(server.requests.filter((request) => request === `GET ${TICKET}/sessions`)).toHaveLength(
      0,
    );
    expect(server.requests.filter((request) => request === `GET ${TICKET}/sign-offs`)).toHaveLength(
      0,
    );
  },
);

/** A mounted section retries its prefetched request's transient failure without refreshing the ticket. */
it("recovers a joined attachment prefetch after one transient failure", async () => {
  const server = serve();
  server.attachments.push({
    event_id: "recovered-attachment",
    position: 0,
    user_id: OWNER,
    session_id: null,
    created_at: 1_700_000_000,
    output: { file_id: "removed-file", filename: "recovered-notes.txt" },
    file: null,
  });
  let finishTicket!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    finishTicket = resolve;
  });
  let failAttachment!: () => void;
  server.attachmentFailureGate = new Promise<void>((resolve) => {
    failAttachment = resolve;
  });
  mount(<TicketView />, undefined, INFO, { ...APP_QUERY_DEFAULTS, retryDelay: 0 });
  try {
    await waitFor(() =>
      expect(
        server.requests.filter((request) => request === `GET ${TICKET}/attachments`),
      ).toHaveLength(1),
    );
    expect(screen.getByLabelText("Loading ticket")).toBeVisible();
    await act(async () => finishTicket());
    expect(await screen.findByRole("region", { name: "Attachments" })).toBeVisible();
    expect(
      server.requests.filter((request) => request === `GET ${TICKET}/attachments`),
    ).toHaveLength(1);
    await act(async () => failAttachment());
    expect(await screen.findByText(/recovered-notes.txt — File no longer available/)).toBeVisible();
    expect(
      server.requests.filter((request) => request === `GET ${TICKET}/attachments`),
    ).toHaveLength(2);
    expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(1);
  } finally {
    await act(async () => {
      finishTicket();
      failAttachment();
    });
  }
});

it("opens a ticket, edits it, mentions a role and attaches a pull request", async () => {
  const server = serve();
  const linkedPullRequest = "https://github.com/example/repo/pull/18551";
  server.outputs.push({ url: linkedPullRequest });
  server.events[0] = comment(
    0,
    `Review **#18551**, code \`#18551\`, escaped \\#18551 and [#18551](https://example.test/notes), plus [docs](https://example.test/guide). ${"Background detail. ".repeat(50)}\n\n[notes]: https://example.test/notes`,
  );
  server.events.push(comment(1, `${"文".repeat(597)}#18551${"文".repeat(300)}`));
  await resolveIdentity();
  const view = mount(<TicketView />);
  const region = await screen.findByRole("region", { name: server.ticket.title });
  const [reference] = await screen.findAllByRole("link", { name: "#18551" });
  expect(reference).toHaveAttribute("href", linkedPullRequest);
  expect(reference.parentElement?.tagName).toBe("P");
  expect(reference.parentElement).toHaveTextContent("plus docs.");
  expect(screen.queryByRole("link", { name: "docs" })).toBeNull();
  expect(reference.parentElement?.textContent?.match(/#18551/g)).toHaveLength(4);
  expect(screen.getAllByRole("link", { name: "#18551" })).toHaveLength(1);
  const partial = screen.getByText(/^文{597}/);
  expect(partial).toHaveTextContent(/#18…$/);
  expect(within(partial).queryByRole("link")).toBeNull();
  const fold = within(reference.closest("p")!.parentElement!.parentElement!).getByRole("button", {
    name: "Show more",
  });
  expect(fold).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(fold);
  const expandedLinks = await screen.findAllByRole("link", { name: "#18551" });
  expect(expandedLinks.map((link) => link.getAttribute("href"))).toEqual([
    linkedPullRequest,
    "https://example.test/notes",
  ]);
  expect(await screen.findByRole("link", { name: "docs" })).toHaveAttribute(
    "href",
    "https://example.test/guide",
  );
  expect(
    within(region).getByText("sign-in", { selector: '[data-streamdown="strong"]' }),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Edit title" }));
  const title = screen.getByRole("textbox", { name: "Title" });
  fireEvent.change(title, { target: { value: "Fix the redirect loop" } });
  server.refuseEdit = true;
  fireEvent.click(screen.getByRole("button", { name: "Save title" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Edit refused");
  expect(title).toHaveValue("Fix the redirect loop");
  const editKey = [...factoryKeys.ticket(PROJECT_ID, TICKET_ID), "edit"];
  let releaseSuccessfulEdit!: () => void;
  server.editGate = new Promise<void>((resolve) => {
    releaseSuccessfulEdit = resolve;
  });
  server.refuseEdit = false;
  fireEvent.click(screen.getByRole("button", { name: "Save title" }));
  await waitFor(() => expect(view.client.isMutating({ mutationKey: editKey })).toBe(1));
  const submission = {
    sent: { title: "Fix the redirect loop" },
    sender: { owner: OWNER, known: true },
    scope: JSON.stringify([OWNER, PROJECT_ID, TICKET_ID]),
  };
  const pending = view.client.getMutationCache().build(view.client, {
    mutationKey: editKey,
    gcTime: Number.POSITIVE_INFINITY,
    mutationFn: async (_variables: typeof submission) => new Promise<void>(() => {}),
  });
  void pending.execute(submission);
  const otherTicketKey = [...factoryKeys.ticket(PROJECT_ID, "a".repeat(32)), "edit"];
  const otherFailure = view.client.getMutationCache().build(view.client, {
    mutationKey: otherTicketKey,
    gcTime: Number.POSITIVE_INFINITY,
    mutationFn: async (_variables: typeof submission) => {
      throw new Error("Another ticket was refused");
    },
  });
  await act(async () => {
    await expect(otherFailure.execute(submission)).rejects.toThrow("Another ticket was refused");
    releaseSuccessfulEdit();
  });
  await screen.findByRole("heading", { name: "Fix the redirect loop" });
  expect(server.ticket.title).toBe("Fix the redirect loop");
  const editAttempts = view.client
    .getMutationCache()
    .findAll({ mutationKey: editKey, exact: true });
  expect(editAttempts).toContain(pending);
  expect(editAttempts).toHaveLength(2);
  expect(
    view.client.getMutationCache().findAll({ mutationKey: otherTicketKey, exact: true }),
  ).toContain(otherFailure);
  act(() => view.client.getMutationCache().remove(pending));

  const box = screen.getByRole("textbox", { name: "Comment" });
  fireEvent.change(box, { target: { value: "Ask @eng" } });
  await screen.findByRole("option", { name: "Engineer" });
  fireEvent.keyDown(box, { key: "Enter" });
  expect(box).toHaveValue("Ask @Engineer ");
  fireEvent.keyDown(box, { key: "Enter" });
  const postedMention = await screen.findByTestId("role-mention-pill");
  expect(postedMention).toBeVisible();
  expect(postedMention).toHaveTextContent("@Engineer");
  expect(postedMention.closest("p")).toHaveTextContent(/^Ask .*@Engineer$/);
  expect(box).toHaveValue("");

  const prs = await screen.findByRole("region", { name: "Pull requests" });
  fireEvent.click(within(prs).getByRole("button", { name: "Attach PR" }));
  fireEvent.change(within(prs).getByRole("textbox", { name: "Pull request URL" }), {
    target: { value: PR },
  });
  fireEvent.click(within(prs).getByRole("button", { name: "Attach" }));
  expect(await within(prs).findByRole("link", { name: /example\/repo #7/ })).toHaveAttribute(
    "href",
    PR,
  );
  view.unmount();
  mount(<TicketView />);
  expect(await screen.findByRole("heading", { name: "Fix the redirect loop" })).toBeVisible();
  expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("");
});

/** A posted comment refreshes activity and enriched board cards without rereading unchanged sections. */
it("applies the comment response while keeping activity and the open board current", async () => {
  const server = serve();
  await resolveIdentity();
  const view = mount(
    <Routes>
      <Route path="/projects/:projectName" element={<BoardView />} />
    </Routes>,
  );
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  await waitFor(() => expect(server.seen).toBe(0));
  server.requests.length = 0;

  fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
    target: { value: "Checked the redirect" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Comment" }));
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="1"]')).toHaveTextContent(
      "Checked the redirect",
    ),
  );
  await waitFor(() => expect(server.seen).toBe(1));
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("");
  expect(screen.getByTestId("factory-card-comments")).toHaveTextContent("1 comment");
  expect(screen.getByTestId("factory-card-comments")).not.toHaveAttribute("data-unread");
  expect(view.client.getQueryData(factoryKeys.ticket(PROJECT_ID, TICKET_ID))).toMatchObject({
    comment_count: 1,
    last_position: 1,
    latest_update: "Checked the redirect",
    updated_at: 1_700_000_101,
  });
  expect(server.requests.toSorted()).toEqual(
    [
      `POST ${TICKET}/comments`,
      `POST ${TICKET}/seen`,
      `GET ${TICKET}/events`,
      `GET ${TICKET}/sign-offs`,
      `GET ${PROJECT}/tickets/summary`,
      ...STAGES.flatMap(() => [`GET ${PROJECT}/tickets`, `GET ${PROJECT}/read-state`]),
    ].toSorted(),
  );
});

/** Cancelling an older detail read preserves the comment's labels without a redundant re-read. */
it("keeps the comment response when an older ticket read is cancelled", async () => {
  const server = serve();
  server.ticket.labels = [{ key: "review", value: "pending" }];
  server.commentLabels = [{ key: "review", value: "settled" }];
  await resolveIdentity();
  const view = mount(<TicketView />);
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: pending");
  let release!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const pending = view.client.refetchQueries({
    queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID),
    exact: true,
  });
  try {
    await waitFor(() => expect(server.ticketReadGate).toBeNull());
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "The new update wins" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await screen.findByText("The new update wins");
    await waitFor(() =>
      expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: settled"),
    );
  } finally {
    await act(async () => {
      release();
      await pending;
    });
  }
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(view.client.getQueryData(factoryKeys.ticket(PROJECT_ID, TICKET_ID))).toMatchObject({
    last_position: 2,
    comment_count: 1,
    latest_update: "The new update wins",
  });
  expect(document.querySelector('[data-ticket-event-position="1"]')).toHaveTextContent(
    "The new update wins",
  );
  expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: settled");
  expect(screen.getByTestId("factory-ticket-labels")).not.toHaveTextContent("review: pending");
  expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(2);
});

/** A comment landing before a reopened reader's first detail must restart its cancelled read. */
it("leaves loading when the comment response arrives before any detail is cached", async () => {
  const server = serve();
  await resolveIdentity();
  function ToggleTicket() {
    const [open, setOpen] = useState(true);
    return (
      <>
        <button type="button" onClick={() => setOpen(!open)}>
          {open ? "Hide ticket" : "Show ticket"}
        </button>
        {open && <TicketView />}
      </>
    );
  }
  const view = mount(<ToggleTicket />);
  const queryKey = factoryKeys.ticket(PROJECT_ID, TICKET_ID);
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  let releaseComment!: () => void;
  server.commentResponseGate = new Promise<void>((resolve) => {
    releaseComment = resolve;
  });
  let releaseDetail!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    releaseDetail = resolve;
  });
  try {
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Checked while reconnecting" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() => expect(server.ticket.last_position).toBe(1));
    fireEvent.click(screen.getByRole("button", { name: "Hide ticket" }));
    // Model detail garbage collection while the pending comment survives closing the panel.
    view.client.removeQueries({ queryKey, exact: true });
    fireEvent.click(screen.getByRole("button", { name: "Show ticket" }));
    await waitFor(() => expect(server.ticketReadGate).toBeNull());
    expect(view.client.getQueryData(queryKey)).toBeUndefined();
    expect(screen.getByLabelText("Loading ticket")).toBeVisible();
    await act(async () => releaseComment());
    await waitFor(() => expect(view.client.isMutating()).toBe(0));
    await act(async () => releaseDetail());
    expect(await screen.findByRole("region", { name: server.ticket.title })).toBeVisible();
    expect(await screen.findByText("Checked while reconnecting")).toBeVisible();
    expect(screen.queryByLabelText("Loading ticket")).toBeNull();
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(3);
  } finally {
    await act(async () => {
      releaseComment();
      releaseDetail();
    });
  }
});

/** A delayed comment response must not strand detail behind activity that already saw a newer edit. */
it("rereads a newer label change when the comment response cancels its detail read", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const server = serve();
  // Detail freshness must not depend on an independent section being available.
  server.sectionStatuses[`${TICKET}/sign-offs`] = 403;
  await resolveIdentity();
  const view = mount(<TicketView />);
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  let releaseComment!: () => void;
  server.commentResponseGate = new Promise<void>((resolve) => {
    releaseComment = resolve;
  });
  let releaseDetail!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    releaseDetail = resolve;
  });
  try {
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Checking the redirect" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() => expect(server.ticket.last_position).toBe(1));
    server.ticket.labels = [{ key: "review", value: "ready" }];
    server.ticket.last_position = 2;
    server.events.push({
      ...comment(2, ""),
      kind: "updated",
      session_id: "lead-session",
      payload: { changes: { labels: server.ticket.labels } },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    await waitFor(() =>
      expect(document.querySelector('[data-ticket-event-position="2"]')).toHaveTextContent(
        "review: ready",
      ),
    );
    await waitFor(() => expect(server.ticketReadGate).toBeNull());
    expect(
      view.client.isFetching({
        queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID),
        exact: true,
      }),
    ).toBe(1);
    expect(screen.getByTestId("factory-ticket-labels")).not.toHaveTextContent("review: ready");
    releaseComment();
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue(""));
    await waitFor(() =>
      expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: ready"),
    );
  } finally {
    await act(async () => {
      releaseComment();
      releaseDetail();
    });
  }
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: ready");
  expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(3);
});

/** Cancelling a detail retry paused in a hidden tab must still recover the newer labels. */
it("rereads a newer label change when the comment response cancels a paused detail retry", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const server = serve();
  server.sectionStatuses[`${TICKET}/sign-offs`] = 403;
  await resolveIdentity();
  const view = mount(<TicketView />, undefined, undefined, {
    retry: 1,
    retryDelay: 0,
    refetchOnWindowFocus: false,
  });
  const queryKey = factoryKeys.ticket(PROJECT_ID, TICKET_ID);
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  let releaseComment!: () => void;
  server.commentResponseGate = new Promise<void>((resolve) => {
    releaseComment = resolve;
  });
  let releaseDetail!: () => void;
  server.ticketReadGate = new Promise<void>((resolve) => {
    releaseDetail = resolve;
  });
  try {
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Checking the redirect" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() => expect(server.ticket.last_position).toBe(1));
    server.ticket.labels = [{ key: "review", value: "ready" }];
    server.ticket.last_position = 2;
    server.events.push({
      ...comment(2, ""),
      kind: "updated",
      session_id: "lead-session",
      payload: { changes: { labels: server.ticket.labels } },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    await waitFor(() =>
      expect(document.querySelector('[data-ticket-event-position="2"]')).toHaveTextContent(
        "review: ready",
      ),
    );
    await waitFor(() => expect(server.ticketReadGate).toBeNull());
    await act(async () => {
      focusManager.setFocused(false);
      server.ticketStatus = 503;
      releaseDetail();
    });
    await waitFor(() => expect(view.client.getQueryState(queryKey)?.fetchStatus).toBe("paused"));
    expect(screen.getByTestId("factory-ticket-labels")).not.toHaveTextContent("review: ready");
    server.ticketStatus = null;
    releaseComment();
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue(""));
    await waitFor(() =>
      expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: ready"),
    );
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(3);
  } finally {
    await act(async () => {
      releaseComment();
      releaseDetail();
      focusManager.setFocused(undefined);
    });
  }
});

/** A failed catch-up must recover newer labels when the delayed comment response arrives. */
it("rereads a newer label change after the detail read exhausts its retries", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const server = serve();
  server.sectionStatuses[`${TICKET}/sign-offs`] = 403;
  await resolveIdentity();
  const view = mount(<TicketView />, undefined, undefined, {
    retry: 3,
    refetchOnWindowFocus: false,
  });
  const queryKey = factoryKeys.ticket(PROJECT_ID, TICKET_ID);
  await screen.findByText("Initial report");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  let releaseComment!: () => void;
  server.commentResponseGate = new Promise<void>((resolve) => {
    releaseComment = resolve;
  });
  try {
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Checking the redirect" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() => expect(server.ticket.last_position).toBe(1));
    server.ticket.labels = [{ key: "review", value: "ready" }];
    server.ticket.last_position = 2;
    server.events.push({
      ...comment(2, ""),
      kind: "updated",
      session_id: "lead-session",
      payload: { changes: { labels: server.ticket.labels } },
    });
    server.ticketStatus = 503;
    await waitFor(
      async () => {
        await act(() => vi.advanceTimersByTimeAsync(100));
        expect(document.querySelector('[data-ticket-event-position="2"]')).toHaveTextContent(
          "review: ready",
        );
      },
      { timeout: 10_000 },
    );
    await waitFor(
      async () => {
        await act(() => vi.advanceTimersByTimeAsync(100));
        expect(view.client.getQueryState(queryKey)).toMatchObject({
          fetchStatus: "idle",
          status: "error",
          error: expect.objectContaining({ status: 503 }),
          data: expect.objectContaining({ last_position: 0 }),
        });
      },
      { timeout: 10_000 },
    );
    expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(5);
    expect(screen.getByTestId("factory-ticket-labels")).not.toHaveTextContent("review: ready");
    server.ticketStatus = null;
    releaseComment();
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue(""));
    await waitFor(() =>
      expect(screen.getByTestId("factory-ticket-labels")).toHaveTextContent("review: ready"),
    );
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(server.requests.filter((request) => request === `GET ${TICKET}`)).toHaveLength(6);
  } finally {
    await act(async () => releaseComment());
  }
});

it.each([
  { submitWithModEnter: false, mobile: false },
  { submitWithModEnter: true, mobile: false },
  { submitWithModEnter: false, mobile: true },
  { submitWithModEnter: true, mobile: true },
])(
  "sends ticket comments with the composer preference ($submitWithModEnter, mobile=$mobile)",
  async ({ submitWithModEnter, mobile }) => {
    // The real textarea, mention menu and mutation guard must agree on who handles Enter.
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(submitWithModEnter));
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: mobile && query.startsWith("(max-width:"),
      addEventListener() {},
      removeEventListener() {},
    }));
    const server = serve();
    await resolveIdentity();
    mount(<TicketView />);
    const box = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Comment" });
    // A mobile layout keeps plain Enter a newline; an attached keyboard's Ctrl+Enter sends.
    const sendKey = { key: "Enter", ctrlKey: submitWithModEnter || mobile };
    fireEvent.keyDown(box, sendKey);
    expect(server.ticket.comment_count).toBe(0);
    fireEvent.change(box, { target: { value: "x".repeat(2000) } });
    fireEvent.keyDown(box, { key: "Enter", altKey: true });
    expect(box.value).toHaveLength(2000);
    box.setSelectionRange(1999, 2000);
    fireEvent.keyDown(box, { key: "Enter", altKey: true });
    expect(box.value).toBe("x".repeat(1999) + "\n");
    fireEvent.change(box, { target: { value: "Ask @eng" } });
    await screen.findByRole("option", { name: "Engineer" });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Engineer ");
    if (!submitWithModEnter && !mobile) {
      for (const modifiers of [{ shiftKey: true }, { isComposing: true }, { keyCode: 229 }]) {
        expect(fireEvent.keyDown(box, { ...sendKey, ...modifiers })).toBe(true);
      }
    }
    expect(fireEvent.keyDown(box, { ...sendKey, repeat: true })).toBe(false);
    if (submitWithModEnter || mobile) expect(fireEvent.keyDown(box, { key: "Enter" })).toBe(true);
    fireEvent.keyDown(box, { key: "Enter", altKey: true });
    expect(box).toHaveValue("Ask @Engineer \n");
    expect(server.ticket.comment_count).toBe(0);

    let release!: () => void;
    server.commentGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fireEvent.keyDown(box, sendKey);
    await screen.findByRole("button", { name: "Posting…" });
    fireEvent.change(box, { target: { value: "Next draft" } });
    fireEvent.keyDown(box, sendKey);
    expect(server.requests.filter((request) => request === `POST ${TICKET}/comments`)).toHaveLength(
      1,
    );
    await act(async () => release());
    const postedMention = await screen.findByTestId("role-mention-pill");
    expect(postedMention).toBeVisible();
    expect(postedMention).toHaveTextContent("@Engineer");
    expect(postedMention.closest("p")).toHaveTextContent(/^Ask .*@Engineer$/);
    expect(box).toHaveValue("Next draft");
    expect(server.ticket.comment_count).toBe(1);

    server.commentGate = null;
    server.refuseComment = true;
    // Touch users still post with the button.
    if (mobile) fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    else fireEvent.keyDown(box, sendKey);
    expect(await screen.findByRole("alert")).toHaveTextContent("Comment unavailable");
    expect(box).toHaveValue("Next draft");
  },
);

it("sorts activity newest first, loads earlier history below it and remembers the order", async () => {
  const server = serve();
  server.eventPageSize = 3;
  const note = (position: number, text: string): TicketEvent => ({
    ...comment(position, text),
    session_id: "unbound-worker",
    payload: { text, audience: "agents" },
  });
  server.events.push(
    comment(1, "Second update"),
    note(2, "First agent note"),
    note(3, "Second agent note"),
    comment(4, "Latest update"),
  );
  server.ticket.last_position = 4;
  await resolveIdentity();
  const user = userEvent.setup();
  const activity = (
    <FactoryTicketActivity
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      firstUnreadPosition={4}
      viewerId={OWNER}
    />
  );
  const positions = () =>
    screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition);
  const entry = (position: string) =>
    screen
      .getAllByTestId("factory-ticket-event")
      .find((item) => item.dataset.ticketEventPosition === position)!;
  const follows = (later: Element, earlier: Element) =>
    (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
  const first = mount(activity);
  await screen.findByText("Latest update");
  expect(positions()).toEqual(["2", "3", "4"]);
  expect(screen.getByTestId("factory-ticket-unread-divider").nextElementSibling).toBe(entry("4"));

  await user.click(screen.getByRole("button", { name: "Sort activity: Oldest first" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Newest first" }));
  // The agent-note fold keeps its header above its notes, which also run newest first.
  expect(positions()).toEqual(["4", "3", "2"]);
  const divider = screen.getByTestId("factory-ticket-unread-divider");
  expect(divider).toHaveAccessibleName("Unread activity above");
  expect(divider.previousElementSibling).toBe(entry("4"));
  const loadEarlier = screen.getByRole("button", { name: "Load earlier activity" });
  expect(follows(loadEarlier, entry("2"))).toBe(true);
  fireEvent.click(loadEarlier);
  expect(await screen.findByText("Initial report")).toBeVisible();
  expect(positions()).toEqual(["4", "3", "2", "1", "0"]);
  expect(localStorage.getItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY)).toBe("newest");

  // A reload, like another ticket, opens newest first.
  first.unmount();
  mount(activity);
  await screen.findByText("Latest update");
  expect(positions()).toEqual(["4", "3", "2"]);
  await user.click(screen.getByRole("button", { name: "Sort activity: Newest first" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Oldest first" }));
  expect(positions()).toEqual(["2", "3", "4"]);
  expect(follows(entry("2"), screen.getByRole("button", { name: "Load earlier activity" }))).toBe(
    true,
  );
  expect(localStorage.getItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY)).toBeNull();
});

it("opens a linked event newest first with later activity loading above it", async () => {
  localStorage.setItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY, "newest");
  const server = serve();
  server.events = Array.from({ length: 241 }, (_, position) =>
    comment(position, `Update ${position}`),
  );
  server.ticket.last_position = 240;
  mount(
    <div data-testid="activity-scroller" style={{ overflowY: "auto", height: 200 }}>
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={null}
      />
    </div>,
    "?event=100",
  );
  const items = () => screen.getAllByTestId("factory-ticket-event");
  const positions = () => items().map((item) => Number(item.dataset.ticketEventPosition));
  const follows = (later: Element, earlier: Element) =>
    (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="100"]')).toHaveAttribute(
      "aria-current",
      "true",
    ),
  );
  const windowed = positions();
  expect(windowed).toEqual([...windowed].sort((a, b) => b - a));
  const later = screen.getByRole("button", { name: "Load more activity" });
  expect(follows(items()[0], later)).toBe(true);
  expect(
    follows(screen.getByRole("button", { name: "Load earlier activity" }), items().at(-1)!),
  ).toBe(true);
  // The reader is on the third entry when later activity loads above it.
  const restoreLayout = mockActivityLayout();
  try {
    const scroller = screen.getByTestId("activity-scroller");
    scroller.scrollTop = 200;
    fireEvent.scroll(scroller);
    const reading = items()[2];
    expect(reading.getBoundingClientRect().top).toBe(-30);
    fireEvent.click(later);
    await waitFor(() => expect(positions()[0]).toBeGreaterThan(windowed[0]));
    expect(reading.getBoundingClientRect().top).toBe(-30);
  } finally {
    restoreLayout();
  }
  const extended = positions();
  expect(extended).toEqual([...extended].sort((a, b) => b - a));
  expect(extended.slice(-windowed.length)).toEqual(windowed);

  // Switching the order while a later page is pending moves its loader below the list.
  let release!: () => void;
  server.eventGate = new Promise<void>((resolve) => {
    release = resolve;
  });
  fireEvent.click(screen.getByRole("button", { name: "Load more activity" }));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Sort activity: Newest first" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Oldest first" }));
  expect(positions()).toEqual([...extended].reverse());
  await act(async () => {
    release();
  });
  await waitFor(() => expect(positions().length).toBeGreaterThan(extended.length));
  const oldestFirst = positions();
  expect(oldestFirst).toEqual([...oldestFirst].sort((a, b) => a - b));
  expect(
    follows(
      screen.getByRole("button", { name: /^Load more activity$|^All activity loaded$/ }),
      items().at(-1)!,
    ),
  ).toBe(true);
});

/**
 * jsdom has no layout: the list starts 50px into a 200px scroller and each entry is 60px tall,
 * with a fold's nested entries below its own row.
 */
function mockActivityLayout(): () => void {
  const box = (top: number, height: number) =>
    ({ top, bottom: top + height, height, left: 0, right: 0, width: 0, x: 0, y: top }) as DOMRect;
  const scrollerOf = () =>
    document.querySelector<HTMLElement>('[data-testid="activity-scroller"]')!;
  const listOf = () => scrollerOf().querySelector('section[aria-label="Ticket activity"] > ol')!;
  const boxes = vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
    this: Element,
  ) {
    const scrolled = scrollerOf().scrollTop;
    if (this === scrollerOf()) return box(0, 200);
    if (this.getAttribute("aria-label") === "Ticket activity") return box(-scrolled, 1000);
    let top = 50 - scrolled;
    if (this === listOf()) return box(top, 60 * listOf().querySelectorAll("li").length);
    for (const item of listOf().children) {
      const nested = item.querySelectorAll("[data-ticket-event-position]");
      if (this === item) return box(top, 60 * (nested.length + 1));
      const index = [...nested].indexOf(this);
      if (index >= 0) return box(top + 60 * (index + 1), 60);
      top += 60 * (nested.length + 1);
    }
    return box(0, 0);
  });
  const heights = vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(function (
    this: Element,
  ) {
    return this.getAttribute("data-testid") === "activity-scroller" ? 200 : 0;
  });
  return () => {
    boxes.mockRestore();
    heights.mockRestore();
  };
}

it("keeps a newest-first reader's place in earlier activity when new activity arrives", async () => {
  localStorage.setItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY, "newest");
  const restoreLayout = mockActivityLayout();
  try {
    const server = serve();
    server.events.push(
      ...Array.from({ length: 6 }, (_, index) => comment(index + 1, `Update ${index + 1}`)),
    );
    server.ticket.last_position = 6;
    await resolveIdentity();
    const { client } = mount(
      <div data-testid="activity-scroller" style={{ overflowY: "auto", height: 200 }}>
        <FactoryTicketActivity
          projectId={PROJECT_ID}
          ticketId={TICKET_ID}
          firstUnreadPosition={null}
          viewerId={OWNER}
        />
      </div>,
    );
    await screen.findByText("Update 6");
    const row = (position: string) =>
      document.querySelector(`[data-ticket-event-position="${position}"]`)!;
    // The reader has scrolled down to Update 4, the third row.
    const scroller = screen.getByTestId("activity-scroller");
    scroller.scrollTop = 200;
    fireEvent.scroll(scroller);
    expect(row("4").getBoundingClientRect().top).toBe(-30);
    server.events.push(comment(7, "Update 7"));
    server.ticket.last_position = 7;
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
    );
    await screen.findByText("Update 7");
    expect(row("7")).toBe(document.querySelector('[data-testid="factory-ticket-event"]'));
    expect(scroller.scrollTop).toBe(260);
    expect(row("4").getBoundingClientRect().top).toBe(-30);
  } finally {
    restoreLayout();
  }
});

it("keeps a newest-first reader's place inside an open edit fold when it grows", async () => {
  localStorage.setItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY, "newest");
  const restoreLayout = mockActivityLayout();
  const edit = (position: number): TicketEvent => ({
    ...comment(position, ""),
    kind: "updated",
    payload: { changes: { description: `Progress ${position}` } },
  });
  try {
    const server = serve();
    server.events.push(edit(1), edit(2), edit(3));
    server.ticket.last_position = 3;
    await resolveIdentity();
    const { client } = mount(
      <div data-testid="activity-scroller" style={{ overflowY: "auto", height: 200 }}>
        <FactoryTicketActivity
          projectId={PROJECT_ID}
          ticketId={TICKET_ID}
          firstUnreadPosition={null}
          viewerId={OWNER}
        />
      </div>,
    );
    await screen.findByText(/edited the description 3 times/);
    fireEvent.click(screen.getByRole("button", { name: "Show description edits" }));
    const row = (position: string) =>
      document.querySelector(`[data-ticket-event-position="${position}"]`)!;
    // The fold's heading is above the view and the reader is on edit 2, nested in it.
    const scroller = screen.getByTestId("activity-scroller");
    scroller.scrollTop = 140;
    fireEvent.scroll(scroller);
    expect(row("2").getBoundingClientRect().top).toBe(-30);
    server.events.push(edit(4));
    server.ticket.last_position = 4;
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
    );
    await screen.findByText(/edited the description 4 times/);
    expect(screen.getByRole("button", { name: "Hide description edits" })).toBeInTheDocument();
    expect(scroller.scrollTop).toBe(200);
    expect(row("2").getBoundingClientRect().top).toBe(-30);
  } finally {
    restoreLayout();
  }
});

it.each(["missing", "cached", "refused"])(
  "reads activity, loads earlier history and follows an output link (%s harness)",
  async (harnessState) => {
    // Paging through rendered Markdown and outputs exercises the real activity/query composition.
    const server = serve();
    server.eventPageSize = 2;
    const diagnosis = `Internal diagnosis\n\n${"Supporting details. ".repeat(60)}`;
    server.events.push(
      comment(1, "Earlier **diagnosis**"),
      {
        ...comment(2, "Ready for review"),
        session_id: "unbound-worker",
      },
      {
        ...comment(3, ""),
        kind: "output",
        system: true,
        payload: { type: "pull_request", url: PR },
      },
      {
        ...comment(4, ""),
        kind: "ask",
        payload: { question: "Ready for review" },
      },
      {
        ...comment(5, diagnosis),
        session_id: "unbound-worker",
        payload: { text: diagnosis, audience: "agents" },
      },
    );
    server.ticket.last_position = 5;
    await resolveIdentity();
    const { client } = mount(
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={null}
        viewerId={OWNER}
      />,
    );
    await screen.findByText("Ready for review");
    expect(await screen.findByText("Internal diagnosis")).toBeVisible();
    expect(screen.getByRole("button", { name: "Show more" })).toBeVisible();
    expect(screen.queryByText("Initial report")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    await screen.findByRole("link", { name: /example\/repo #7/ });
    expect(screen.getByRole("link", { name: /example\/repo #7/ })).toHaveAttribute("href", PR);
    fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    expect(await screen.findByText("Initial report")).toBeVisible();
    expect(screen.getByText("diagnosis", { selector: '[data-streamdown="strong"]' })).toBeVisible();
    await waitFor(() => expect(server.seen).toBe(5));
    expect(screen.queryByRole("button", { name: "Load earlier activity" })).toBeNull();
    expect(screen.getAllByText("Ready for review")).toHaveLength(2);
    expect(screen.queryByText(/, for you/)).toBeNull();
    expect(screen.getAllByTitle("An agent, on behalf of you")).toHaveLength(2);
    if (harnessState !== "missing") {
      act(() => {
        client.setQueryData(["conversation-backfill", "unbound-worker"], {
          id: "unbound-worker",
          harness: "codex-native",
        });
      });
      if (harnessState === "refused") {
        await act(async () => {
          await client
            .fetchQuery({
              queryKey: ["conversation-backfill", "unbound-worker"],
              queryFn: () => {
                throw new ApiError("Forbidden", 403, null);
              },
              retry: false,
            })
            .catch(() => undefined);
        });
      }
    }
    const harnessResolved = harnessState === "cached";
    expect(
      screen.getAllByTitle(`${harnessResolved ? "Codex" : "An agent"}, on behalf of you`),
    ).toHaveLength(2);
    for (const position of [2, 5]) {
      const row = document.querySelector(`[data-ticket-event-position="${position}"]`)!;
      expect(row.querySelector('[data-harness-icon="codex"]') !== null).toBe(harnessResolved);
      if (harnessResolved) {
        expect(row).not.toHaveTextContent("An agent");
        expect(row.querySelector('[data-harness-icon="codex"]')).toHaveClass("size-5");
      } else expect(row.querySelector(".lucide-bot")).not.toBeNull();
    }
    expect(screen.getByText("System")).toBeVisible();
    expect(server.requests.some((request) => request.includes("/v1/sessions/"))).toBe(false);
    expect(screen.getAllByRole("img", { name: "Agent" })).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Hide 1 agent note" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(
      screen
        .getAllByTestId("factory-ticket-event")
        .map((entry) => entry.dataset.ticketEventPosition),
    ).toEqual(["0", "1", "2", "3", "4", "5"]);
  },
);

it("folds edits after intervening notes and preserves the unread marker", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-01-01T12:00:00Z"));
  const server = serve();
  server.eventPageSize = 3;
  const edit = (position: number): TicketEvent => ({
    ...comment(position, ""),
    created_at: Math.floor(Date.now() / 1000) - 430 - Math.max(0, 5 - position) * 10,
    kind: "updated",
    session_id: "lead-session",
    payload: { changes: { description: `Progress ${position}` } },
  });
  server.roles[0] = { ...server.roles[0], active_session_id: "lead-session" };
  const note = (position: number, text: string): TicketEvent => ({
    ...comment(position, text),
    session_id: "lead-session",
    payload: { text, audience: "agents" },
  });
  server.events.push(
    edit(1),
    note(2, "Review the diagnosis"),
    edit(3),
    note(4, "Next step: review the fix"),
    edit(5),
    note(6, "Check the result"),
  );
  server.ticket.last_position = 6;
  await resolveIdentity();
  const { client } = mount(
    <>
      <Link to="?event=3">See second edit</Link>
      <Link to="?event=5">See current summary</Link>
      <Link to="?event=9">See newest edit</Link>
      <Link to="?event=100">See distant activity</Link>
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={1}
        viewerId={OWNER}
      />
    </>,
  );
  act(() => {
    client.setQueryData(["session", "lead-session"], {
      id: "lead-session",
      harness: "codex-native",
    });
  });
  const loneRow = await waitFor(() => {
    const row = document.querySelector('[data-ticket-event-position="5"]');
    expect(row).not.toBeNull();
    return row!;
  });
  fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
  const summary = await screen.findByText(/edited the description 3 times/);
  expect(document.querySelector('[data-ticket-event-position="5"]')).toBe(loneRow);
  fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
  await screen.findByText("Initial report");
  await waitFor(() => expect(summary).toHaveTextContent(/Lead.*edited the description 3 times/));
  expect(summary).not.toHaveTextContent("for you");
  const folded = summary.closest("li")!;
  expect(folded.querySelector("[data-harness-icon]")).toBeNull();
  expect(within(folded).getByText("Lead")).toHaveAttribute("title", "Lead, on behalf of you");
  const actor = within(folded).getByText("Lead");
  expect(actor).toHaveTextContent("Lead, on behalf of you");
  expect(within(actor).getByText(", on behalf of you")).toHaveClass("sr-only");
  expect(within(folded).getByText("7m")).toBeVisible();
  expect(within(folded).queryByText(/since/)).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(30_000));
  expect(within(folded).getByText("7m", { exact: true })).toBeVisible();
  expect(within(folded).getByText(/since/)).toHaveTextContent("since 8m");
  await act(() => vi.advanceTimersByTimeAsync(30_000));
  expect(within(folded).getByText("8m")).toBeVisible();
  expect(within(folded).queryByText(/since/)).toBeNull();
  expect(screen.getByText("Next step: review the fix")).toBeVisible();
  expect(screen.getByTestId("factory-ticket-unread-divider").nextElementSibling).toHaveTextContent(
    "Hide 2 agent notes",
  );
  expect(
    screen.getAllByTestId("factory-ticket-event").map((entry) => entry.dataset.ticketEventPosition),
  ).toEqual(["0", "2", "4", "5", "6"]);
  expect(screen.getAllByRole("button", { name: "Hide 2 agent notes" })).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: "Hide 1 agent note" })).toHaveLength(1);
  expect(screen.getByText("Next step: review the fix").closest("li")).not.toBe(folded);
  fireEvent.click(screen.getByRole("button", { name: "Show description edits" }));
  expect(
    within(folded)
      .getAllByTestId("factory-ticket-event")
      .map((entry) => entry.dataset.ticketEventPosition),
  ).toEqual(["1", "3"]);
  fireEvent.click(screen.getByRole("button", { name: "Hide description edits" }));
  expect(within(folded).queryAllByTestId("factory-ticket-event")).toHaveLength(0);
  fireEvent.click(screen.getByRole("link", { name: "See current summary" }));
  await waitFor(() => expect(folded).toHaveAttribute("aria-current", "true"));
  expect(within(folded).getByRole("button", { name: "Show description edits" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  expect(within(folded).queryAllByTestId("factory-ticket-event")).toHaveLength(0);
  fireEvent.click(screen.getByRole("link", { name: "See second edit" }));
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="3"]')).toHaveAttribute(
      "aria-current",
      "true",
    ),
  );
  fireEvent.click(screen.getByRole("button", { name: "Hide 1 agent note" }));
  server.events.push(note(7, "Awaiting review"));
  server.ticket.last_position = 7;
  await act(() =>
    client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
  );
  const growingRun = await screen.findByRole("button", { name: "2 agent notes" });
  expect(growingRun).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("Check the result")).toBeNull();
  expect(screen.queryByText("Awaiting review")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Hide 2 agent notes" }));
  server.events.push(comment(8, "Ready for the next check"), edit(9));
  server.ticket.last_position = 9;
  await act(() =>
    client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
  );
  const extended = await screen.findByText(/edited the description 4 times/);
  const extendedFold = extended.closest("li")!;
  expect(
    within(extendedFold).getByRole("button", { name: "Hide description edits" }),
  ).toHaveAttribute("aria-expanded", "true");
  expect(document.querySelectorAll('[data-ticket-event-position="9"]')).toHaveLength(1);
  expect(document.querySelectorAll('[aria-current="true"]')).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: /^(Hide )?\d+ agent notes?$/ })).toHaveLength(1);
  expect(screen.getByRole("button", { name: "4 agent notes" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  expect(
    Array.from(extendedFold.parentElement!.children)
      .filter((entry) => entry.getAttribute("data-testid") === "factory-ticket-event")
      .map((entry) => entry.getAttribute("data-ticket-event-position")),
  ).toEqual(["0", "8", "9"]);
  expect(within(extendedFold).getAllByTestId("factory-ticket-event")).toHaveLength(3);
  fireEvent.click(screen.getByRole("link", { name: "See newest edit" }));
  await waitFor(() => expect(extendedFold).toHaveAttribute("aria-current", "true"));
  expect(document.querySelectorAll('[aria-current="true"]')).toHaveLength(1);
  expect(document.querySelectorAll('[data-ticket-event-position="9"]')).toHaveLength(1);
  server.events.push(comment(100, "Distant activity"));
  server.ticket.last_position = 100;
  fireEvent.click(screen.getByRole("link", { name: "See distant activity" }));
  await screen.findByText("Distant activity");
  expect(screen.queryByRole("button", { name: /^(Hide )?\d+ agent notes?$/ })).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "See second edit" }));
  expect(
    await screen.findByRole("button", {
      name: "4 agent notes",
    }),
  ).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("Review the diagnosis")).toBeNull();
});

it.each(["opened", "untouched", "linked", "expanded"])(
  "preserves %s note state when description edits merge note runs",
  async (state) => {
    const server = serve();
    const edit = (position: number): TicketEvent => ({
      ...comment(position, ""),
      kind: "updated",
      session_id: "lead-session",
      payload: { changes: { description: `Progress ${position}` } },
    });
    const note = (position: number, text: string): TicketEvent => ({
      ...comment(position, text),
      session_id: "lead-session",
      payload: { text, audience: "agents" },
    });
    const laterNote =
      state === "expanded"
        ? `Next step: review the fix\n\n${"Supporting details. ".repeat(60)}\n\nEnd of diagnosis.`
        : "Next step: review the fix";
    server.events.push(edit(1), note(2, "Review the diagnosis"), edit(3), note(4, laterNote));
    server.ticket.last_position = 4;
    await resolveIdentity();
    const { client } = mount(
      <div data-testid="activity-scroller" style={{ overflowY: "auto", height: 200 }}>
        <FactoryTicketActivity
          projectId={PROJECT_ID}
          ticketId={TICKET_ID}
          lastPosition={4}
          firstUnreadPosition={null}
          viewerId={OWNER}
        />
      </div>,
      state === "linked" ? "?event=2" : "",
    );
    await screen.findByText("Review the diagnosis");
    const runs = screen.getAllByRole("button", { name: "Hide 1 agent note" });
    const laterRow = document.querySelector<HTMLElement>('[data-ticket-event-position="4"]')!;
    const list = laterRow.parentElement;
    if (state === "expanded") {
      fireEvent.click(within(laterRow).getByRole("button", { name: "Show more" }));
      expect(await screen.findByText("End of diagnosis.", { exact: false })).toBeVisible();
    } else {
      fireEvent.click(runs[1]);
      if (state === "opened") {
        fireEvent.click(runs[0]);
        fireEvent.click(runs[0]);
      }
    }
    if (state === "linked") {
      expect(document.querySelector('[data-ticket-event-position="2"]')).toHaveAttribute(
        "aria-current",
        "true",
      );
    }
    const scroller = screen.getByTestId("activity-scroller");
    scroller.scrollTop = 180;
    server.events.push(edit(5));
    server.ticket.last_position = 5;
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
    );
    await screen.findByText(/edited the description 3 times/);
    const open = state === "opened" || state === "expanded";
    expect(
      screen.getByRole("button", { name: open ? "Hide 2 agent notes" : "2 agent notes" }),
    ).toHaveAttribute("aria-expanded", String(open));
    expect(screen.getAllByRole("button", { name: /^(Hide )?\d+ agent notes?$/ })).toHaveLength(1);
    if (open) {
      expect(screen.getByText("Review the diagnosis")).toBeVisible();
      if (state === "expanded") {
        expect(document.querySelector('[data-ticket-event-position="4"]')).toBe(laterRow);
        expect(laterRow.parentElement).toBe(list);
        expect(within(laterRow).getByRole("button", { name: "Show less" })).toBeVisible();
        expect(screen.getByText("End of diagnosis.", { exact: false })).toBeVisible();
      } else {
        expect(screen.getByText("Next step: review the fix")).toBeVisible();
      }
    } else {
      expect(screen.queryByText("Review the diagnosis")).toBeNull();
      expect(screen.queryByText("Next step: review the fix")).toBeNull();
    }
    expect(scroller.scrollTop).toBe(180);
  },
);

function ActivityLinks({ loadedPosition }: { loadedPosition: number }) {
  const navigate = useNavigate();
  return (
    <>
      {[100, 101, loadedPosition].map((position) => (
        <button type="button" key={position} onClick={() => navigate(`?event=${position}`)}>
          Event {position}
        </button>
      ))}
      <button type="button" onClick={() => navigate("?")}>
        Clear event link
      </button>
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={null}
      />
    </>
  );
}

it.each([true, false])(
  "jumps in one request and pages contiguously from both window edges (newest first: %s)",
  async (newestFirst) => {
    const server = serve();
    server.events = Array.from({ length: 241 }, (_, position) =>
      comment(position, `Update ${position}`),
    );
    server.ticket.last_position = 240;
    server.eventStatus = 403;
    let release!: () => void;
    server.eventGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const loadedPosition = newestFirst ? 220 : 20;
    mount(
      <ActivityLinks loadedPosition={loadedPosition} />,
      `?event=100`,
      {
        ...INFO,
        factory_ticket_events_newest_first: newestFirst,
      },
      { retry: 3, retryDelay: 0 },
    );
    expect(await screen.findByRole("status", { name: "Loading activity" })).toBeVisible();
    expect(server.eventQueries.map((params) => Object.fromEntries(params))).toEqual([
      newestFirst
        ? { limit: "50", newest_first: "true", before_position: "104" }
        : { limit: "50", since_position: "96" },
    ]);
    await act(async () => {
      release();
    });
    const positions = () =>
      screen
        .getAllByTestId("factory-ticket-event")
        .map((entry) => Number(entry.dataset.ticketEventPosition));
    const current = (position: number) =>
      document.querySelector(`[data-ticket-event-position="${position}"]`);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load activity.");
    expect(server.eventQueries).toHaveLength(1);
    expect(screen.queryByRole("status", { name: "Loading activity" })).toBeNull();
    server.eventStatus = null;
    fireEvent.click(screen.getByRole("button", { name: "Event 101" }));
    await waitFor(() => expect(current(101)).toHaveAttribute("aria-current", "true"));
    expect(server.eventQueries).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Event 100" }));
    await waitFor(() => expect(current(100)).toHaveAttribute("aria-current", "true"));
    expect(server.eventQueries).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    await waitFor(() => expect(positions()).toHaveLength(100));
    server.eventStatus = 403;
    fireEvent.click(screen.getByRole("button", { name: "Load more activity" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load more activity.");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(positions()).toHaveLength(100);
    server.eventStatus = null;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(positions()).toHaveLength(150));
    expect(server.seen).toBe(-1);
    const first = newestFirst ? 5 : 48;
    expect(positions()).toEqual(Array.from({ length: 150 }, (_, index) => first + index));
    expect(server.eventQueries.slice(2).map((params) => Object.fromEntries(params))).toEqual(
      newestFirst
        ? [
            { limit: "50", newest_first: "true", after: "55" },
            { limit: "50", since_position: "104" },
            { limit: "50", since_position: "104" },
          ]
        : [
            { limit: "50", since_position: "47", before_position: "98" },
            { limit: "50", after: "147" },
            { limit: "50", after: "147" },
          ],
    );
    const beforeFailedJump = positions();
    server.eventStatus = 403;
    server.eventGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fireEvent.click(screen.getByRole("button", { name: `Event ${loadedPosition}` }));
    expect(await screen.findByRole("status", { name: "Loading activity" })).toBeVisible();
    expect(positions()).toEqual(beforeFailedJump);
    await act(async () => {
      release();
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load activity.");
    expect(positions()).toEqual(beforeFailedJump);
    server.eventStatus = null;
    server.eventGate = null;
    fireEvent.click(screen.getByRole("button", { name: "Clear event link" }));
    await waitFor(() =>
      expect(positions()).toEqual(
        Array.from({ length: 50 }, (_, index) => (newestFirst ? 191 : 0) + index),
      ),
    );
    expect(server.eventQueries).toHaveLength(7);
    await waitFor(() => expect(server.seen).toBe(newestFirst ? 240 : 49));
    fireEvent.click(screen.getByRole("button", { name: `Event ${loadedPosition}` }));
    await waitFor(() => expect(current(loadedPosition)).toHaveAttribute("aria-current", "true"));
    expect(server.eventQueries).toHaveLength(7);
  },
);

it.each([
  { newestFirst: true, legacy: false, refreshOnly: false, fallback: "" },
  { newestFirst: false, legacy: false, refreshOnly: false, fallback: "" },
  { newestFirst: false, legacy: true, refreshOnly: false, fallback: "" },
  { newestFirst: false, legacy: true, refreshOnly: true, fallback: "" },
  { newestFirst: false, legacy: false, refreshOnly: false, fallback: "no push" },
  { newestFirst: true, legacy: false, refreshOnly: false, fallback: "disconnected" },
])(
  "catches up an exhausted event window through push and local comments (newest first: $newestFirst, legacy: $legacy, ignores refresh only: $refreshOnly, fallback: $fallback)",
  async ({ newestFirst, legacy, refreshOnly, fallback }) => {
    if (legacy) {
      const server = serve();
      server.ignoreSincePosition = !refreshOnly;
      server.ignoreBeforePosition = true;
      server.ignoreNewestFirst = true;
      server.events = Array.from({ length: 120 }, (_, position) =>
        comment(position, `Update ${position}`),
      );
      server.ticket.last_position = 119;
      mount(<TicketView />, `?ticket=${TICKET_ID}&event=10`, {
        ...INFO,
        factory_ticket_events_newest_first: false,
      });
      await screen.findByText(refreshOnly ? "Update 56" : "Update 49");
      fireEvent.click(screen.getByRole("button", { name: "Load more activity" }));
      await screen.findByText(refreshOnly ? "Update 106" : "Update 99");
      fireEvent.click(screen.getByRole("button", { name: "Load more activity" }));
      await screen.findByText("Update 119");
      server.ignoreSincePosition = true;
      const beforeRefresh = server.eventQueries.length;
      fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
        target: { value: "Local comment after legacy history" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Comment" }));
      await waitFor(() =>
        expect(document.querySelector('[data-ticket-event-position="120"]')).toHaveTextContent(
          "Local comment after legacy history",
        ),
      );
      expect(
        server.eventQueries.slice(beforeRefresh).map((params) => Object.fromEntries(params)),
      ).toEqual(
        refreshOnly
          ? [
              { limit: "50", since_position: "119" },
              { after: "106", limit: "50" },
            ]
          : [{ after: "99", limit: "50" }],
      );
      expect(
        screen
          .getAllByTestId("factory-ticket-event")
          .map((entry) => Number(entry.dataset.ticketEventPosition)),
      ).toEqual(
        Array.from(
          { length: refreshOnly ? 114 : 121 },
          (_, index) => index + (refreshOnly ? 7 : 0),
        ),
      );
      expect(screen.queryByRole("button", { name: "Load more activity" })).toBeNull();
      expect(document.querySelector('[data-ticket-event-position="10"]')).toHaveAttribute(
        "aria-current",
        "true",
      );
      return;
    }
    const sockets: ActivitySocket[] = [];
    // Exercise the real subscription and transport using server frames at the WebSocket boundary.
    class ActivitySocket {
      static readonly OPEN = 1;
      readyState = 0;
      onopen: (() => void) | null = null;
      onclose: ((event: CloseEvent) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      sent: unknown[] = [];
      constructor() {
        sockets.push(this);
      }
      send(message: string) {
        this.sent.push(JSON.parse(message));
      }
      close() {
        this.readyState = 3;
        this.onclose?.({ code: 1000, reason: "" } as CloseEvent);
      }
      open() {
        this.readyState = ActivitySocket.OPEN;
        this.onopen?.();
      }
      advance(position: number) {
        this.onmessage?.({
          data: JSON.stringify({
            type: "ticket_activity",
            project_id: PROJECT_ID,
            ticket_id: TICKET_ID,
            position,
          }),
        } as MessageEvent);
      }
    }
    vi.stubGlobal("WebSocket", ActivitySocket);
    if (fallback) vi.useFakeTimers({ shouldAdvanceTime: true });
    const pushed = fallback !== "no push";
    const server = serve({ push: pushed });
    server.events = Array.from({ length: 101 }, (_, position) =>
      comment(position, `Update ${position}`),
    );
    server.ticket.last_position = 100;
    await resolveIdentity();
    if (fallback === "disconnected") vi.setSystemTime(Date.now() + 10 * 60_000);
    if (pushed) await resolveServerInfo(fallback === "disconnected");
    mount(<TicketView />, `?ticket=${TICKET_ID}&event=100`, {
      ...INFO,
      ticket_activity_push: pushed,
      factory_ticket_events_newest_first: newestFirst,
    });
    await screen.findByText("Update 100");
    fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    await waitFor(() =>
      expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(newestFirst ? 100 : 54),
    );
    if (pushed) {
      await waitFor(() => expect(sockets).toHaveLength(1));
      act(() => {
        sockets[0].open();
        sockets[0].advance(100);
        if (fallback === "disconnected") sockets[0].close();
      });
    }
    const initialRequests = server.eventQueries.length;
    server.events.push(comment(101, "Arrived through push"));
    server.ticket.last_position = 101;
    if (fallback) {
      expect(screen.queryByText("Arrived through push")).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
    } else {
      act(() => {
        sockets[0].advance(101);
        sockets[0].advance(101);
      });
    }
    await screen.findByText("Arrived through push");
    expect(
      server.eventQueries.slice(initialRequests).map((params) => Object.fromEntries(params)),
    ).toEqual([{ limit: "50", since_position: "100" }]);
    expect(document.querySelector('[data-ticket-event-position="100"]')).toHaveAttribute(
      "aria-current",
      "true",
    );
    expect(server.seen).toBe(-1);
    server.events.push(comment(102, "Another actor's update"), comment(103, "One more update"));
    server.ticket.last_position = 103;
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Local comment beyond the window bound" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() =>
      expect(document.querySelector('[data-ticket-event-position="104"]')).toHaveTextContent(
        "Local comment beyond the window bound",
      ),
    );
    expect(
      server.eventQueries.slice(initialRequests + 1).map((params) => Object.fromEntries(params)),
    ).toEqual([{ limit: "50", since_position: "101" }]);
    const positions = screen
      .getAllByTestId("factory-ticket-event")
      .map((entry) => Number(entry.dataset.ticketEventPosition));
    const start = newestFirst ? 1 : 47;
    expect(positions).toEqual(Array.from({ length: 105 - start }, (_, index) => start + index));
    expect(server.seen).toBe(-1);
  },
);

it.each([false, true])(
  "falls back once when the server ignores the window bound (repeated cursor: %s)",
  async (repeatedCursor) => {
    const server = serve();
    server.events = Array.from({ length: 160 }, (_, position) =>
      comment(position, `Update ${position}`),
    );
    server.ignoreBeforePosition = true;
    server.repeatEventCursor = repeatedCursor;
    mount(
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={null}
      />,
      "?event=10",
    );
    if (repeatedCursor) {
      await waitFor(() =>
        expect(screen.getByRole("status")).toHaveTextContent("This activity item is unavailable."),
      );
    } else {
      await waitFor(() =>
        expect(document.querySelector('[data-ticket-event-position="10"]')).toHaveAttribute(
          "aria-current",
          "true",
        ),
      );
    }
    expect(server.eventQueries.map((params) => Object.fromEntries(params))).toEqual([
      { limit: "50", newest_first: "true", before_position: "14" },
      { limit: "50", newest_first: "true" },
      { limit: "50", newest_first: "true", after: "110" },
      ...(!repeatedCursor ? [{ limit: "50", newest_first: "true", after: "60" }] : []),
    ]);
  },
);

it("accepts a window bounding an unavailable event without seeking", async () => {
  const server = serve();
  server.events = Array.from({ length: 241 }, (_, position) =>
    comment(position, `Update ${position}`),
  ).filter((entry) => entry.position !== 100);
  mount(
    <FactoryTicketActivity
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      firstUnreadPosition={null}
    />,
    "?event=100",
    {
      ...INFO,
      factory_ticket_events_newest_first: true,
    },
  );
  await screen.findByText("This activity item is unavailable.");
  expect(server.eventQueries).toHaveLength(1);
  expect(document.querySelector('[aria-current="true"]')).toBeNull();
});

it.each(["oldest", "newest"])(
  "caps automatic legacy seeking while keeping manual paging available (%s first)",
  async (order) => {
    localStorage.setItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY, order);
    const server = serve();
    server.events = Array.from({ length: 34 }, (_, position) =>
      comment(position, `Update ${position}`),
    );
    server.eventPageSize = 1;
    server.ignoreBeforePosition = true;
    mount(
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={null}
      />,
      "?event=0",
    );
    const notice = await screen.findByText(
      "This activity item hasn’t loaded yet. Use Load earlier activity to continue.",
    );
    expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(30);
    expect(server.eventQueries).toHaveLength(31);
    const more = screen.getByRole("button", { name: "Load earlier activity" });
    expect(more).toBeVisible();
    // The notice sits on the same side of the list as the button it names.
    const list = screen.getAllByTestId("factory-ticket-event")[0].parentElement!;
    const below = (element: Element) =>
      (list.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
    expect([below(notice), below(more)]).toEqual(
      order === "newest" ? [true, true] : [false, false],
    );
    fireEvent.click(more);
    await waitFor(() => expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(31));
    expect(server.eventQueries).toHaveLength(32);
  },
);

it("loads older entries on a forward-only server without reverse paging", async () => {
  // Without newest-first paging there is no sort, and a stored newest-first choice is ignored.
  localStorage.setItem(TICKET_ACTIVITY_ORDER_STORAGE_KEY, "newest");
  const server = serve();
  server.events = Array.from({ length: 241 }, (_, position) =>
    comment(position, `Update ${position}`),
  );
  server.ignoreBeforePosition = true;
  server.ignoreNewestFirst = true;
  mount(
    <FactoryTicketActivity
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      firstUnreadPosition={null}
    />,
    "?event=100",
    {
      ...INFO,
      factory_ticket_events_newest_first: false,
    },
  );
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="100"]')).toHaveAttribute(
      "aria-current",
      "true",
    ),
  );
  fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
  await waitFor(() => expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(100));
  expect(
    screen
      .getAllByTestId("factory-ticket-event")
      .map((entry) => Number(entry.dataset.ticketEventPosition)),
  ).toEqual(Array.from({ length: 100 }, (_, index) => index + 47));
  expect(server.eventQueries.map((params) => Object.fromEntries(params))).toEqual([
    { limit: "50", since_position: "96" },
    { limit: "50", since_position: "46", before_position: "97" },
  ]);
  expect(screen.queryByRole("button", { name: /^Sort activity/ })).toBeNull();
});

it.each([false, true])(
  "shows a question once, as its full comment, and lands a link and unread mark there (legacy: %s)",
  async (legacy) => {
    // The ask's question is the comment capped at 500 characters, so only the comment has it all.
    const text = `${"Which release window should we use? ".repeat(15)}Reply by Friday.`;
    const server = serve();
    server.eventPageSize = 2;
    server.events.push(
      { ...comment(1, text), payload: { text, audience: "human", ask: true } },
      {
        ...comment(2, ""),
        kind: "ask",
        payload: { reason: "question", question: text.slice(0, 500) },
      },
      { ...comment(3, ""), kind: "ask", payload: { reason: "question", question: "Ship it?" } },
    );
    server.ticket.last_position = 3;
    let release!: () => void;
    const pairedCommentGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    if (legacy) {
      server.ignoreBeforePosition = true;
      server.events.push(
        ...Array.from({ length: 6 }, (_, index) => comment(index + 4, `Later update ${index}`)),
      );
      server.ticket.last_position = 9;
      server.eventGate = pairedCommentGate;
      server.eventGateAfter = "2";
    }
    await resolveIdentity();
    mount(
      <FactoryTicketActivity
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        firstUnreadPosition={2}
        viewerId={OWNER}
      />,
      `/projects/Payments?ticket=${TICKET_ID}&event=2`,
    );
    const unreadBefore = () =>
      screen.getByTestId("factory-ticket-unread-divider").nextElementSibling as HTMLElement;
    const entry = (position: string) =>
      screen
        .getAllByTestId("factory-ticket-event")
        .find((item) => item.dataset.ticketEventPosition === position)!;
    await screen.findByText("Ship it?");
    expect(unreadBefore()).toBe(entry("2"));
    expect(entry("2")).toHaveAttribute("aria-current", "true");
    if (!legacy) {
      server.eventGate = pairedCommentGate;
      fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    }
    await screen.findByText("Loading earlier activity…");
    expect(unreadBefore()).toBe(entry("2"));
    await act(async () => {
      release();
    });
    await screen.findByText("Initial report");
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(legacy ? ["0", "1", "3", "4", "5", "6", "7", "8", "9"] : ["0", "1", "3"]);
    expect(entry("1")).toHaveTextContent(/asked a question.*Reply by Friday\./);
    expect(entry("1")).not.toHaveTextContent("commented");
    expect(entry("1")).toHaveAttribute("aria-current", "true");
    // The delayed comment replaces the ask's entry and takes its unread boundary.
    expect(unreadBefore()).toBe(entry("1"));
    expect(entry("3")).toHaveTextContent(/asked a question.*Ship it\?/);
  },
);

it.each(["note", "edit"])(
  "centers a followed %s only when its row placement changes",
  async (kind) => {
    // jsdom has no layout, so the scroller and the linked entry get fixed boxes here.
    const box = (top: number, height: number) =>
      ({ top, bottom: top + height, height, left: 0, right: 0, width: 0, x: 0, y: top }) as DOMRect;
    const boxes = vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
      this: Element,
    ) {
      if (this.getAttribute("data-testid") === "activity-scroller") return box(100, 200);
      if ((this as HTMLElement).dataset.ticketEventPosition === "2") {
        const scroller = document.querySelector<HTMLElement>('[data-testid="activity-scroller"]')!;
        const nested = this.parentElement?.closest('[data-testid="factory-ticket-event"]');
        return box(100 + (nested ? 900 : 600) - scroller.scrollTop, 40);
      }
      return box(0, 0);
    });
    const heights = vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(function (
      this: Element,
    ) {
      return this.getAttribute("data-testid") === "activity-scroller" ? 200 : 0;
    });
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    const windowScroll = vi.spyOn(window, "scrollTo");
    const server = serve();
    server.eventPageSize = 2;
    const edit = (position: number): TicketEvent => ({
      ...comment(position, ""),
      kind: "updated",
      payload: { changes: { description: `Progress ${position}` } },
    });
    const note = (position: number): TicketEvent => ({
      ...comment(position, `Agent note ${position}`),
      session_id: "worker",
      payload: { text: `Agent note ${position}`, audience: "agents" },
    });
    server.events.push(
      kind === "note" ? note(1) : edit(1),
      kind === "note" ? note(2) : edit(2),
      kind === "note" ? note(3) : comment(3, "Last note"),
    );
    server.ticket.last_position = 3;
    await resolveIdentity();
    const { container, client } = mount(
      <div data-testid="page-scroller" style={{ overflowY: "auto", height: 300 }}>
        <div style={{ height: 800 }} />
        <div data-testid="activity-scroller" style={{ overflowY: "auto", height: 200 }}>
          <FactoryTicketActivity
            projectId={PROJECT_ID}
            ticketId={TICKET_ID}
            lastPosition={3}
            firstUnreadPosition={null}
            viewerId={OWNER}
          />
        </div>
      </div>,
      `/projects/Payments?ticket=${TICKET_ID}&event=2`,
    );
    const pageScroller = container.querySelector<HTMLElement>('[data-testid="page-scroller"]')!;
    const activity = container.querySelector<HTMLElement>('[data-testid="activity-scroller"]')!;
    pageScroller.scrollTop = 150;
    await waitFor(() =>
      expect(container.querySelector('[data-ticket-event-position="2"]')).toHaveAttribute(
        "aria-current",
        "true",
      ),
    );
    const linked = container.querySelector<HTMLElement>('[data-ticket-event-position="2"]')!;
    // Centering the 40px entry in the 200px scroller puts its top at 600 - 80 = 520.
    await waitFor(() => expect(activity.scrollTop).toBe(520));
    expect(scrollIntoView.mock.contexts).not.toContain(linked);
    expect(windowScroll).not.toHaveBeenCalled();
    expect(pageScroller.scrollTop).toBe(150);
    if (kind === "note") {
      expect(screen.getByRole("button", { name: "Hide 2 agent notes" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      fireEvent.click(screen.getByRole("button", { name: "Hide 2 agent notes" }));
      activity.scrollTop = 100;
      server.events.push(note(4));
      server.ticket.last_position = 4;
      await act(() =>
        client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
      );
      expect(await screen.findByRole("button", { name: "3 agent notes" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(activity.scrollTop).toBe(100);
      activity.scrollTop = 0;
      fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
      await screen.findByText("Initial report");
      expect(screen.getByRole("button", { name: "4 agent notes" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(activity.scrollTop).toBe(0);
      fireEvent.click(screen.getByRole("button", { name: "4 agent notes" }));
      expect(container.querySelector('[data-ticket-event-position="2"]')).toHaveAttribute(
        "aria-current",
        "true",
      );
      expect(activity.scrollTop).toBe(0);
    } else {
      activity.scrollTop = 100;
      server.events.push(edit(4));
      server.ticket.last_position = 4;
      await act(() =>
        client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
      );
      await screen.findByText(/edited the description 2 times/);
      expect(screen.getByRole("button", { name: "Hide description edits" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      const highlighted = container.querySelectorAll('[aria-current="true"]');
      expect(highlighted).toHaveLength(1);
      expect(highlighted[0]).toHaveAttribute("data-ticket-event-position", "2");
      await waitFor(() => expect(activity.scrollTop).toBe(820));
      fireEvent.click(screen.getByRole("button", { name: "Hide description edits" }));
      activity.scrollTop = 300;
      server.events.push(edit(5));
      server.ticket.last_position = 5;
      await act(() =>
        client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) }),
      );
      await screen.findByText(/edited the description 3 times/);
      expect(screen.getByRole("button", { name: "Show description edits" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(activity.scrollTop).toBe(300);
      activity.scrollTop = 0;
      fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
      await screen.findByText("Initial report");
      await screen.findByText(/edited the description 4 times/);
      expect(screen.getByRole("button", { name: "Show description edits" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(activity.scrollTop).toBe(0);
    }
    expect(pageScroller.scrollTop).toBe(150);
    boxes.mockRestore();
    heights.mockRestore();
    scrollIntoView.mockRestore();
    windowScroll.mockRestore();
  },
);

it("shows an automatic board check as System, not as the project owner who authorizes it", async () => {
  // The entry keeps the owner's user id for authorization; the feed only changes its display.
  const server = serve();
  server.events.push(
    { ...comment(1, "Board check: this ticket has stalled."), system: true },
    comment(2, "Looking into it"),
  );
  server.ticket.last_position = 2;
  await resolveIdentity();
  mount(
    <FactoryTicketActivity
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      firstUnreadPosition={null}
      viewerId={PERSON}
    />,
  );
  await screen.findByText("Looking into it");
  const entry = (position: string) =>
    screen
      .getAllByTestId("factory-ticket-event")
      .find((item) => item.dataset.ticketEventPosition === position)!;
  expect(within(entry("1")).getByText("System")).toBeVisible();
  expect(within(entry("1")).queryByTestId("factory-avatar")).toBeNull();
  expect(within(entry("2")).getByTestId("factory-avatar")).toBeVisible();
});

it("keeps an already loaded full ask on the decision card after following an unrelated event link", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const server = serve();
  const text = `${"Which release window should we use? ".repeat(15)}Keep the complete rollout context.`;
  server.events = [
    ...Array.from({ length: 499 }, (_, position) => comment(position, `Update ${position}`)),
    { ...comment(499, text), payload: { text, audience: "human", ask: true } },
    {
      ...comment(500, ""),
      kind: "ask",
      payload: { reason: "question", question: text.slice(0, 500) },
    },
    ...Array.from({ length: 500 }, (_, index) => comment(index + 501, `Update ${index + 501}`)),
  ];
  server.ticket = {
    ...server.ticket,
    last_position: 1000,
    ask: { reason: "question", question: text.slice(0, 500), responders: [OWNER], position: 500 },
  };
  await resolveIdentity();
  const { client } = mount(
    <>
      <Link to={`?ticket=${TICKET_ID}&event=120`}>Earlier context</Link>
      <Link to={`?ticket=${TICKET_ID}`}>Clear activity target</Link>
      <TicketView />
    </>,
  );
  const card = await screen.findByRole("region", { name: "Question for you" });
  await screen.findByText("Update 1000");
  fireEvent.click(within(card).getByRole("button", { name: "Show more" }));
  expect(card).toHaveTextContent("The rest of this question hasn’t loaded here.");
  fireEvent.click(within(card).getByRole("button", { name: "See the full ask" }));
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="499"]')).toHaveAttribute(
      "aria-current",
      "true",
    ),
  );
  expect(card).toHaveTextContent("Keep the complete rollout context.");
  fireEvent.click(screen.getByRole("link", { name: "Earlier context" }));
  await waitFor(() =>
    expect(document.querySelector('[data-ticket-event-position="120"]')).toHaveAttribute(
      "aria-current",
      "true",
    ),
  );
  expect(card).toHaveTextContent("Keep the complete rollout context.");
  expect(card).not.toHaveTextContent("The rest of this question hasn’t loaded here.");
  const askWindowKey = [
    ...factoryKeys.ticket(PROJECT_ID, TICKET_ID),
    "events",
    true,
    "window",
    500,
  ];
  expect(client.getQueryData(askWindowKey)).toBeDefined();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5 * 60_000 + 1000);
  });
  expect(client.getQueryData(askWindowKey)).toBeUndefined();
  expect(card).toHaveTextContent("Keep the complete rollout context.");
  expect(card).not.toHaveTextContent("The rest of this question hasn’t loaded here.");
  fireEvent.click(screen.getByRole("link", { name: "Clear activity target" }));
  await screen.findByText("Update 1000");
  expect(card).toHaveTextContent("Keep the complete rollout context.");
  expect(card).not.toHaveTextContent("The rest of this question hasn’t loaded here.");
});

it("folds a long ask on its card, then jumps to and expands the whole comment", async () => {
  // The card's question is capped at 500 characters, so the rest exists only in the ask's
  // comment, which may not be on the loaded activity page yet.
  const text = `${"Which release window should we use? ".repeat(15)}Reply by Friday.`;
  const server = serve();
  server.events.push(
    { ...comment(1, text), payload: { text, audience: "human", ask: true } },
    {
      ...comment(2, ""),
      kind: "ask",
      payload: { reason: "question", question: text.slice(0, 500) },
    },
    ...Array.from({ length: 58 }, (_, index) => comment(index + 3, `Later update ${index}`)),
    comment(61, "Noted"),
  );
  server.ticket = {
    ...server.ticket,
    last_position: 61,
    ask: { reason: "question", question: text.slice(0, 500), responders: [OWNER], position: 2 },
  };
  await resolveIdentity();
  mount(<TicketView />);
  const card = await screen.findByRole("region", { name: "Question for you" });
  await screen.findByText("Noted");
  expect(card).not.toHaveTextContent("Reply by Friday.");
  const composer = screen.getByRole("textbox", { name: "Comment" });
  fireEvent.change(composer, { target: { value: "Keep this draft" } });
  const reply = within(card).getByRole("button", { name: "Reply" });
  expect(reply).toHaveClass("bg-primary-cta");
  fireEvent.click(reply);
  expect(composer).toHaveFocus();
  expect(composer).toHaveValue("Keep this draft");
  const fold = within(card).getByRole("button", { name: "Show more" });
  expect(fold).toHaveAttribute("aria-expanded", "false");
  expect(document.getElementById(fold.getAttribute("aria-controls")!)).toHaveTextContent(
    "Which release window",
  );
  fireEvent.click(fold);
  expect(fold).toHaveAttribute("aria-expanded", "true");
  expect(card).toHaveTextContent("The rest of this question hasn’t loaded here.");
  const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
  const beforeJump = server.eventQueries.length;
  fireEvent.click(within(card).getByRole("button", { name: "See the full ask" }));
  const entry = (position: string) =>
    screen
      .getAllByTestId("factory-ticket-event")
      .find((item) => item.dataset.ticketEventPosition === position);
  await waitFor(() => expect(entry("1")).toHaveAttribute("aria-current", "true"));
  expect(server.eventQueries.slice(beforeJump).map((params) => Object.fromEntries(params))).toEqual(
    [{ limit: "50", newest_first: "true", before_position: "6" }],
  );
  // The window supplies the full comment, and the timeline scrolls to it once it shows.
  await waitFor(() => expect(scroll.mock.contexts).toContain(entry("1")));
  expect(card).toHaveTextContent("Reply by Friday.");
  expect(card).not.toHaveTextContent("hasn’t loaded");
  // Following it again scrolls back to the comment the timeline shows, not the hidden ask.
  const scrolled = scroll.mock.calls.length;
  fireEvent.click(within(card).getByRole("button", { name: "See the full ask" }));
  expect(scroll.mock.calls.length).toBeGreaterThan(scrolled);
  expect(scroll.mock.contexts.at(-1)).toBe(entry("1"));
  expect(server.eventQueries).toHaveLength(beforeJump + 1);
  scroll.mockRestore();
  fireEvent.click(within(card).getByRole("button", { name: "Show less" }));
  expect(fold).toHaveAttribute("aria-expanded", "false");
  expect(card).not.toHaveTextContent("Reply by Friday.");
});

it("combines a sign-off ask and pending approval into one card and submits the approval", async () => {
  const server = serve();
  server.ticket.ask = {
    reason: "risk-ok",
    question: "Please review the release risk.",
    responders: [OWNER],
    raised_by_session_id: "conv_lead",
  };
  const approval = {
    id: "risk-ok",
    name: "Risk approval",
    scope: "ticket" as const,
    stages: [],
    applies: true,
    recorded: false,
    eligible: true,
    action: "approve" as const,
    unavailable_reason: null,
  };
  server.signOffs = {
    snapshot: "a".repeat(64),
    last_position: server.ticket.last_position,
    pending: [approval],
    approvals: [approval],
    stored_commits: [],
  };
  await resolveIdentity();
  mount(<TicketView />);
  const card = await screen.findByRole("region", { name: "Your approval is needed" });
  const approve = await within(card).findByRole("button", { name: "Approve Risk approval" });
  expect(screen.getAllByRole("region", { name: /approval.*needed/ })).toHaveLength(1);
  expect(within(card).getAllByText("Your approval is needed")).toHaveLength(1);
  expect(card).toHaveTextContent("Please review the release risk.");
  expect(within(card).queryByRole("button", { name: "Reply" })).toBeNull();
  fireEvent.click(approve);
  expect(await screen.findByRole("region", { name: "Approvals" })).toHaveTextContent("Approved");
  await waitFor(() =>
    expect(screen.queryByRole("region", { name: "Your approval is needed" })).toBeNull(),
  );
  expect(
    server.calls.filter((call) => call.method === "POST" && call.path.endsWith("/sign-offs")),
  ).toEqual([expect.objectContaining({ body: { key: "risk-ok", snapshot: "a".repeat(64) } })]);
});

it("keeps a recorded wait visible beside the ticket's open question", async () => {
  const server = serve();
  server.ticket = {
    ...server.ticket,
    labels: [{ key: "waiting", value: "until T-55 and T-46 merge" }],
    ask: { reason: "question", question: "Start now?", responders: [OWNER], position: 1 },
  };
  await resolveIdentity();
  mount(<TicketView />);

  expect(await screen.findByRole("region", { name: "Recorded wait" })).toHaveTextContent(
    "until T-55 and T-46 merge",
  );
  expect(screen.getByRole("region", { name: "Question for you" })).toHaveTextContent("Start now?");
});

// The comment and its ask show as one entry, so relinking from one to the other changes nothing
// the timeline watches; and from any other link, the old entry must not take the click's scroll.
it.each([
  ["the ask's comment", "1"],
  ["another entry", "3"],
])(
  "scrolls to the ask's comment on the first full-ask click from a link to %s",
  async (_case, linked) => {
    const text = `${"Which release window should we use? ".repeat(15)}Reply by Friday.`;
    const server = serve();
    server.events.push(
      { ...comment(1, text), payload: { text, audience: "human", ask: true } },
      {
        ...comment(2, ""),
        kind: "ask",
        payload: { reason: "question", question: text.slice(0, 500) },
      },
      comment(3, "Noted"),
    );
    server.ticket = {
      ...server.ticket,
      last_position: 3,
      ask: { reason: "question", question: text.slice(0, 500), responders: [OWNER], position: 2 },
    };
    await resolveIdentity();
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
    mount(<TicketView />, `/projects/Payments?ticket=${TICKET_ID}&event=${linked}`);
    const card = await screen.findByRole("region", { name: "Question for you" });
    const entry = (position: string) =>
      screen
        .getAllByTestId("factory-ticket-event")
        .find((item) => item.dataset.ticketEventPosition === position);
    // The link lands first; the click must then scroll again by itself.
    await waitFor(() => expect(scroll.mock.contexts).toContain(entry(linked)));
    const landed = scroll.mock.calls.length;
    fireEvent.click(within(card).getByRole("button", { name: "See the full ask" }));
    await waitFor(() => expect(scroll.mock.contexts.slice(landed)).toContain(entry("1")));
    expect(scroll.mock.contexts.slice(landed)).not.toContain(entry("3"));
    scroll.mockRestore();
  },
);

it.each(["", "login"])(
  "keeps search focus and both header rows when Factory loads (pending query %j)",
  async (pendingQuery) => {
    const server = serve({ headerControls: true });
    let loadSettings!: () => void;
    server.settingsGate = new Promise<void>((resolve) => {
      loadSettings = resolve;
    });
    await resolveIdentity();
    mountBoard();
    const pendingSearch = await screen.findByRole("searchbox", { name: "Search project" });
    pendingSearch.focus();
    fireEvent.change(pendingSearch, { target: { value: pendingQuery } });
    loadSettings();
    const readySearch = await screen.findByRole("searchbox", { name: "Search tickets" });
    expect(readySearch).toHaveValue(pendingQuery);
    expect(readySearch).toHaveFocus();
    fireEvent.change(readySearch, { target: { value: "login" } });
    expect(readySearch).toHaveValue("login");
    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    await screen.findByRole("link", { name: /Fix the login redirect/ });
    const header = within(screen.getByRole("banner", { name: "Project header" }));
    expect(await header.findByRole("button", { name: /^Total spend:/ })).toBeVisible();
    expect(header.getByRole("button", { name: "New ticket" })).toBeVisible();
    expect(header.getByRole("button", { name: "Connections" })).toBeVisible();
    expect(header.queryByRole("searchbox")).toBeNull();
  },
);

it("keeps the settings form mounted while toggling Factory from the header", async () => {
  const server = serve({ headerControls: true });
  await resolveIdentity();
  mountBoard();
  const header = within(screen.getByRole("banner", { name: "Project header" }));
  await header.findByRole("button", { name: "New ticket" });
  // Keep the real header's settings form mounted while the toggle saves.
  fireEvent.click(header.getByRole("button", { name: "Project settings" }));
  const settingsDialog = await screen.findByRole("dialog", { name: "Project settings" });
  const settingsFields = within(settingsDialog);
  const worktree = settingsFields.getByTestId("project-settings-worktree");
  if (worktree.getAttribute("aria-checked") !== "true") fireEvent.click(worktree);
  const branch = settingsFields.getByTestId("project-settings-base-branch");
  fireEvent.change(branch, { target: { value: "unsaved-header-branch" } });
  const toggleFactory = async (enabled: boolean) => {
    await waitFor(() =>
      expect(settingsFields.getByRole("switch", { name: "Factory" })).toBeEnabled(),
    );
    fireEvent.click(settingsFields.getByRole("switch", { name: "Factory" }));
    await waitFor(() =>
      expect(settingsFields.getByRole("switch", { name: "Factory" })).toHaveAttribute(
        "aria-checked",
        String(enabled),
      ),
    );
    await waitFor(() => {
      const newTicketButton = header.queryByText("New ticket");
      if (enabled) expect(newTicketButton).not.toBeNull();
      else expect(newTicketButton).toBeNull();
    });
    expect(screen.getByRole("dialog", { name: "Project settings" })).toBe(settingsDialog);
    expect(branch).toHaveValue("unsaved-header-branch");
    expect(server.enabled).toBe(enabled);
  };
  await toggleFactory(false);
  await toggleFactory(true);
  fireEvent.click(settingsFields.getByRole("button", { name: "Cancel" }));
});

it("combines and clears board filters beside the header's grouping control", async () => {
  const server = serve({ headerControls: true });
  await resolveIdentity();
  mountBoard();
  const controls = within(await screen.findByRole("region", { name: "Board controls" }));
  const views = within(controls.getByRole("navigation", { name: "Project views" }));
  expect(views.getAllByRole("link").map((link) => link.textContent)).toEqual(["Board", "Config"]);
  // One Filter menu beside Group holds the filters; no selection shows every ticket.
  const funnel = controls.getByRole("button", { name: "Filter tickets" });
  expect(funnel.nextElementSibling).toBe(
    controls.getByRole("button", { name: "Group tickets into lanes" }),
  );
  expect(controls.queryByRole("button", { name: "All tickets" })).toBeNull();
  fireEvent.keyDown(funnel, { key: "ArrowDown" });
  fireEvent.click(await screen.findByRole("menuitem", { name: "Ticket action" }));
  fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: "Needs input" }));
  fireEvent.click(screen.getByRole("menuitem", { name: /^Owner/ }));
  fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: "Yours" }));
  await waitFor(() =>
    expect(
      server.ticketQueries.some(
        (params) => params.get("needs") === "input" && params.get("owner") === OWNER,
      ),
    ).toBe(true),
  );
  expect(funnel).toHaveAccessibleName("Filter tickets, 2 applied");
  const beforeReset = server.ticketQueries.length;
  fireEvent.click(screen.getByRole("menuitem", { name: "Clear filters" }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(funnel).toHaveAccessibleName("Filter tickets");
  await waitFor(() =>
    expect(
      server.ticketQueries
        .slice(beforeReset)
        .some((params) => !params.has("needs") && !params.has("owner")),
    ).toBe(true),
  );
});

it("passes the current stage from the header's stage editor into a Connections preset", async () => {
  const server = serve({ headerControls: true });
  await resolveIdentity();
  mountBoard();
  const header = within(screen.getByRole("banner", { name: "Project header" }));
  const controls = within(await screen.findByRole("region", { name: "Board controls" }));
  fireEvent.pointerDown(controls.getByRole("button", { name: "Group tickets into lanes" }), {
    button: 0,
  });
  fireEvent.click(await screen.findByRole("menuitemradio", { name: "None" }));
  expect(controls.queryByRole("button", { name: "Edit stages" })).toBeNull();
  fireEvent.pointerDown(header.getByRole("button", { name: /^Project actions for/ }), {
    button: 0,
  });
  fireEvent.click(await screen.findByRole("menuitem", { name: "Edit stages" }));
  const dialog = await screen.findByRole("dialog", { name: "Edit stages" });
  const stage = await within(dialog).findByRole("textbox", { name: "Stage name 1" });
  fireEvent.change(stage, { target: { value: "Queued" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await screen.findByText("Queued");
  expect(server.stages[0].name).toBe("Queued");
  // The relocated header must pass the current project stage into its preset.
  fireEvent.click(header.getByRole("button", { name: "Connections" }));
  fireEvent.click(
    within(await screen.findByRole("region", { name: "Jira" })).getByRole("button", {
      name: "Open",
    }),
  );
  fireEvent.click(
    within(await screen.findByRole("dialog", { name: "Connections · Jira" })).getByRole("button", {
      name: "Set up automation",
    }),
  );
  const instructions = await screen.findByTestId<HTMLTextAreaElement>("task-trigger-instructions");
  expect(instructions.value).toContain('initial stage "Queued" (stage_id "open")');
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("keeps ticket search through permission changes and a phone header remount", async () => {
  const server = serve({ headerControls: true });
  await resolveIdentity();
  const view = mountBoard();
  const header = within(screen.getByRole("banner", { name: "Project header" }));
  const controls = within(await screen.findByRole("region", { name: "Board controls" }));
  fireEvent.change(controls.getByRole("searchbox", { name: "Search tickets" }), {
    target: { value: "login" },
  });
  const results = await screen.findByRole("region", { name: "Ticket search results" });
  const link = await within(results).findByRole("link", { name: /Fix the login redirect/ });
  fireEvent.click(link);
  expect(await screen.findByRole("region", { name: "Fix the login redirect" })).toBeVisible();
  expect(screen.getByLabelText("Current route")).toHaveTextContent(`ticket=${TICKET_ID}`);
  server.permissionLevel = LEVEL_READ;
  await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) }));
  await waitFor(() => expect(header.queryByRole("button", { name: "New ticket" })).toBeNull());
  expect(controls.queryByRole("button", { name: "Edit stages" })).toBeNull();
  expect(controls.getByRole("searchbox", { name: "Search tickets" })).toHaveValue("login");
  view.unmount();
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.startsWith("(max-width:"),
    addEventListener() {},
    removeEventListener() {},
  }));
  mount(<BoardView />, "/projects/Payments", CONNECTIONS_INFO);
  const phoneControls = within(await screen.findByRole("region", { name: "Board controls" }));
  fireEvent.click(phoneControls.getByRole("button", { name: "Search tickets" }));
  const phoneSearch = await screen.findByRole("searchbox", { name: "Search tickets" });
  expect(phoneSearch).toHaveValue("login");
  fireEvent.keyDown(phoneSearch, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("searchbox")).toBeNull());
  expect(phoneControls.getByRole("button", { name: "Search tickets" })).toHaveFocus();
});

it.each<{ levels?: FactoryShareLevel[]; owner: boolean; checkLayout?: boolean }>([
  { owner: true, checkLayout: true },
  { levels: ["viewer"], owner: true },
  { levels: ["viewer", "editor"], owner: true },
  { levels: ["viewer", "editor", "manager"], owner: true },
  { levels: [], owner: true },
  { levels: ["viewer", "editor", "manager"], owner: false },
])(
  "offers reported share levels while preserving stored access ($levels, $owner)",
  async ({ levels, owner, checkLayout }) => {
    const server = serve();
    server.grantableLevels = levels;
    const otherShares: FactoryShare[] = Array.from({ length: 16 }, (_, index) => ({
      user_id: `person-${index}@example.test`,
      level: "viewer",
      factory_enabled: true,
    }));
    server.shares = [{ user_id: PERSON, level: "editor", factory_enabled: true }, ...otherShares];
    await resolveIdentity();
    mount(<ShareOpener owner={owner} />);
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    const dialog = await screen.findByRole("dialog", { name: "Share Payments" });
    await within(dialog).findByText(PERSON);
    expect(within(dialog).queryByText(/^(The project owner|You|Owner)$/)).toBeNull();
    if (checkLayout) {
      expect(dialog).toHaveClass("flex", "flex-col", "max-h-[min(85dvh,40rem)]");
      expect(dialog).not.toHaveClass("grid");
      expect(dialog).not.toHaveClass("overflow-hidden");
      expect(dialog).not.toHaveClass("overflow-y-auto");
      const people = within(dialog).getByRole("list", { name: "People with access" });
      const scroller = people.parentElement!;
      expect(scroller.parentElement).toBe(dialog);
      expect(scroller).toHaveClass("min-h-0", "flex-1", "overflow-y-auto");
      expect(dialog.querySelectorAll(".overflow-y-auto")).toHaveLength(1);
      expect(within(people).getAllByRole("listitem")).toHaveLength(17);
      expect(
        within(dialog).getByRole("heading", { name: "Share Payments" }).parentElement,
      ).toHaveClass("shrink-0");
      const userField = within(dialog).getByRole("combobox", { name: "User ID" });
      const form = userField.closest("form")!;
      expect(form.parentElement).toBe(dialog);
      expect(form).toHaveClass("shrink-0", "flex-wrap");
      expect(userField.parentElement!.parentElement).toHaveClass("basis-full", "sm:basis-0");
      fireEvent.change(userField, { target: { value: "reader" } });
      const suggestions = await within(dialog).findByRole("listbox");
      expect(form).toContainElement(suggestions);
      expect(scroller).not.toContainElement(suggestions);
      fireEvent.keyDown(userField, { key: "Escape" });
      fireEvent.change(userField, { target: { value: "" } });
    }
    expect(within(dialog).getByLabelText(`Level for ${PERSON}`)).toHaveTextContent("Editor");
    const selector = within(dialog).getByRole("combobox", { name: "Level for the new share" });
    if (levels?.length === 0) {
      expect(selector).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Share" })).toBeDisabled();
      expect(within(dialog).getByRole("status")).toHaveTextContent(
        "Sharing is turned off on this server.",
      );
    } else {
      fireEvent.click(selector);
      expect(
        screen.getAllByRole("option").map((option) => option.textContent?.toLowerCase()),
      ).toEqual(levels ?? ["viewer", "editor", "manager"]);
      fireEvent.click(screen.getByRole("option", { name: "Viewer" }));
    }
    if (levels?.length === 1) {
      expect(
        within(dialog).getByText("Only read-only sharing is available for this project."),
      ).toBeVisible();
      // A stored Editor share can still be lowered in place to an allowed level.
      fireEvent.click(within(dialog).getByRole("combobox", { name: `Level for ${PERSON}` }));
      expect(screen.getByRole("option", { name: "Editor" })).toHaveAttribute(
        "aria-disabled",
        "true",
      );
      fireEvent.click(screen.getByRole("option", { name: "Viewer" }));
      await waitFor(() =>
        expect(server.shares.find((share) => share.user_id === PERSON)?.level).toBe("viewer"),
      );
    }
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${PERSON}` }));
    await waitFor(() => expect(within(dialog).queryByText(PERSON)).toBeNull());
    expect(server.shares).toEqual(otherShares);
  },
);

// The board link is rebased, and an embedding host's transform builds the URL.
it.each([
  {
    host: "standalone",
    transform: undefined,
    expected: `${window.location.origin}/workspace/omni/projects/Payments?projectId=${PROJECT_ID}`,
  },
  {
    host: "an embedding host",
    transform: (path: string) => `https://host.example.com/embed#${path}`,
    expected: `https://host.example.com/embed#/workspace/omni/projects/Payments?projectId=${PROJECT_ID}`,
  },
])("copies the board link from the share dialog ($host)", async ({ transform, expected }) => {
  serve();
  setOmnigentHostConfig({ transformShareLink: transform });
  await resolveIdentity();
  mount(
    <RoutingProvider value={basenamedRouting("/workspace/omni")}>
      <ShareOpener />
    </RoutingProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const dialog = await screen.findByRole("dialog", { name: "Share Payments" });
  const copy = within(dialog).getByRole("button", { name: "Copy link" });
  expect(copy.closest('[data-slot="dialog-footer"]')).toHaveClass("sm:justify-start");

  const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  const setClipboard = (value: unknown) =>
    Object.defineProperty(navigator, "clipboard", { configurable: true, value });
  const writeText = vi.fn().mockResolvedValue(undefined);
  try {
    setClipboard(undefined);
    Object.defineProperty(document, "execCommand", { configurable: true, value: () => false });
    fireEvent.click(copy);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Couldn’t copy the link.");

    setClipboard({ writeText });
    fireEvent.click(copy);
    expect(await within(dialog).findByRole("button", { name: "Copied" })).toBeInTheDocument();
  } finally {
    delete (document as { execCommand?: unknown }).execCommand;
    if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
    else delete (navigator as { clipboard?: unknown }).clipboard;
  }
  expect(writeText).toHaveBeenCalledWith(expected);
  expect(within(dialog).queryByRole("alert")).toBeNull();
});

// A delayed refusal must remain visible when a user attempts to dismiss Share mid-write.
it("keeps pending sharing open until its error is visible", async () => {
  const server = serve();
  let finish!: () => void;
  server.shareGate = new Promise<void>((resolve) => {
    finish = resolve;
  });
  server.refuseShare = true;
  await resolveIdentity();
  mount(<SettingsView />);
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const dialog = await screen.findByRole("dialog", { name: "Share Payments" });
  const person = within(dialog).getByRole("combobox", { name: "User ID" });
  fireEvent.change(person, { target: { value: PERSON } });
  fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
  await waitFor(() => expect(person).toBeDisabled());
  fireEvent.keyDown(dialog, { key: "Escape" });
  fireEvent.pointerDown(document.body, { button: 0, pointerType: "mouse" });
  fireEvent.pointerUp(document.body, { button: 0, pointerType: "mouse" });
  fireEvent.click(document.body);
  finish();
  expect(await screen.findByRole("alert")).toHaveTextContent("Sharing did not finish");
  expect(dialog).toBeVisible();
  expect(server.shares).toEqual([]);
  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it.each(["standalone", "host", "host with member"])(
  "shares a project across recipient lookup states (%s)",
  async (mode) => {
    const hostSearch = mode !== "standalone";
    const preloadMember = mode !== "host";
    const server = serve();
    let finishEmptySearch!: () => void;
    const emptySearch = new Promise<void>((resolve) => {
      finishEmptySearch = resolve;
    });
    let finishMemberSearch!: () => void;
    const memberSearch = new Promise<void>((resolve) => {
      finishMemberSearch = resolve;
    });
    let rejectEmptySearch = true;
    if (hostSearch) {
      setOmnigentHostConfig({
        searchUsers: async (query) => {
          if (query === "stranger@example.test") {
            await emptySearch;
            if (rejectEmptySearch) {
              rejectEmptySearch = false;
              throw new Error("Directory unavailable");
            }
          }
          if (query.toLowerCase().includes("read")) {
            await memberSearch;
            return [{ userId: PERSON }];
          }
          return [];
        },
      });
    }
    if (preloadMember) {
      server.shares = [{ user_id: PERSON, level: "viewer", factory_enabled: true }];
    }
    await resolveIdentity();
    mount(<SettingsView />);
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    const dialog = await screen.findByRole("dialog", { name: "Share Payments" });
    // The host boundary supplies new people; standalone suggestions use existing shares.
    if (preloadMember) await within(dialog).findByText(PERSON);
    const person = within(dialog).getByRole("combobox", { name: "User ID" });
    const user = userEvent.setup();
    if (mode !== "host with member") {
      await user.click(person);
      fireEvent.change(person, { target: { value: "stranger@example.test" } });
      expect(within(dialog).queryByRole("option")).toBeNull();
      if (hostSearch) {
        // Enter must not submit before the debounce or during a lookup.
        await user.keyboard("{Enter}");
        expect(server.shares).toEqual([]);
        expect(person).toHaveValue("stranger@example.test");
        await within(dialog).findByText("Searching…");
        expect(within(dialog).getByRole("status")).toHaveTextContent(
          "Enter waits for people search",
        );
        await user.keyboard("{Enter}");
        expect(server.shares).toEqual([]);
        expect(person).toHaveValue("stranger@example.test");
        await act(async () => {
          finishEmptySearch();
        });
        // Failed lookup and keyboard retry must not silently grant a typed prefix.
        await within(dialog).findByRole("button", { name: "Retry search" });
        expect(within(dialog).getByRole("status")).toHaveTextContent("People search failed");
        expect(within(dialog).queryByText("No matches")).toBeNull();
        await user.keyboard("{Escape}{Enter}");
        expect(server.shares).toEqual([]);
        const reopenedRetry = within(dialog).getByRole("button", { name: "Retry search" });
        expect(reopenedRetry).toBeVisible();
        await user.tab();
        expect(reopenedRetry).toHaveFocus();
        await user.keyboard("{Escape}");
        expect(person).toHaveFocus();
        expect(within(dialog).queryByRole("button", { name: "Retry search" })).toBeNull();
        await user.keyboard("{Enter}{Tab}{Enter}");
        await within(dialog).findByText("No matches");
        expect(person).toHaveFocus();
      }
      // Empty-list navigation must still allow native submission of an unmatched ID.
      await user.keyboard("{ArrowUp}{Enter}");
      await within(dialog).findByRole("button", {
        name: "Stop sharing with stranger@example.test",
      });
      expect(server.shares.some((share) => share.user_id === "stranger@example.test")).toBe(true);
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Stop sharing with stranger@example.test" }),
      );
      await waitFor(() => expect(within(dialog).queryByText("stranger@example.test")).toBeNull());
    }
    await user.click(person);
    fireEvent.change(person, { target: { value: "REAd" } });
    if (preloadMember) {
      expect(within(dialog).getByRole("option", { name: PERSON })).toBeVisible();
      fireEvent.keyDown(person, { key: "ArrowDown" });
    }
    if (hostSearch) {
      await within(dialog).findByText("Searching…");
      if (preloadMember) {
        // A highlighted option must remain a real DOM target while the host lookup runs.
        const activeId = person.getAttribute("aria-activedescendant");
        expect(activeId).toBeTruthy();
        expect(document.getElementById(activeId!)).toBeVisible();
      }
      await act(async () => {
        finishMemberSearch();
      });
    } else {
      await act(async () => {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 350);
        });
      });
    }
    expect(await within(dialog).findByRole("option", { name: PERSON })).toBeVisible();
    if (!preloadMember) fireEvent.keyDown(person, { key: "ArrowDown" });
    // A duplicate-only host response must preserve the member highlighted before debounce.
    await user.keyboard("{Enter}");
    expect(server.requests).not.toContain(`PUT ${PROJECT}/factory/shares/REAd`);
    expect(person).toHaveValue(PERSON);
    fireEvent.click(within(dialog).getByRole("combobox", { name: "Level for the new share" }));
    fireEvent.click(screen.getByRole("option", { name: "Editor" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    await within(dialog).findByText(PERSON);
    await waitFor(() =>
      expect(
        within(dialog).getByRole("combobox", { name: `Level for ${PERSON}` }),
      ).toHaveTextContent("Editor"),
    );
    expect(server.shares).toEqual([{ user_id: PERSON, level: "editor", factory_enabled: true }]);
    await user.click(person);
    fireEvent.change(person, { target: { value: "REAd" } });
    expect(await within(dialog).findAllByRole("option", { name: PERSON })).toHaveLength(1);
    await user.keyboard("{Enter}");
    expect(person).toHaveValue("REAd");
    expect(server.requests).not.toContain(`PUT ${PROJECT}/factory/shares/REAd`);
    fireEvent.change(person, { target: { value: "" } });
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${PERSON}` }));
    await waitFor(() => expect(within(dialog).queryByText(PERSON)).toBeNull());
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  },
);

// Connections must retain Pause and Resume as well as linking and unlinking.
it("parses Slack links and completes the channel lifecycle", async () => {
  const server = serve();
  await resolveIdentity();
  const { client } = mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
  let slack = await openSlackConnections();
  await within(slack).findByText("No connections configured.");
  const channel = () => within(slack).getByRole("textbox", { name: "Channel link or ID" });
  const workspace = () => within(slack).getByRole("textbox", { name: "Workspace ID (optional)" });
  fireEvent.change(channel(), { target: { value: "C0123ABCD" } });
  expect(channel()).toHaveValue("C0123ABCD");
  fireEvent.change(workspace(), { target: { value: "T0789IJKL" } });
  fireEvent.change(channel(), {
    target: { value: "https://app.slack.com/client/T0123ABCD/C0123ABCD" },
  });
  expect(channel()).toHaveValue("C0123ABCD");
  expect(workspace()).toHaveValue("T0123ABCD");
  fireEvent.change(channel(), { target: { value: "G0456EFGH" } });
  expect(workspace()).toHaveValue("");
  fireEvent.change(channel(), {
    target: { value: "https://app.slack.com/client/T0123ABCD/C0123ABCD" },
  });
  // A new Copy-link URL must not inherit the previous link's workspace.
  fireEvent.change(channel(), {
    target: { value: "https://example.enterprise.slack.com/archives/G0456EFGH?from=channel" },
  });
  expect(channel()).toHaveValue("G0456EFGH");
  expect(workspace()).toHaveValue("");
  fireEvent.change(within(slack).getByRole("textbox", { name: "Channel name (optional)" }), {
    target: { value: "project-updates" },
  });
  fireEvent.click(within(slack).getByRole("button", { name: "Link channel" }));
  expect(await within(slack).findByText("#project-updates")).toBeVisible();
  expect(server.links[0]).toMatchObject({ channel_id: "G0456EFGH", team_id: null });
  server.connections.slack_count = 1;
  server.connections.configured_count = 1;
  fireEvent.keyDown(screen.getByRole("dialog", { name: "Connections · Slack" }), { key: "Escape" });
  const trigger = screen.getByRole("button", { name: "Connections" });
  await waitFor(() => expect(trigger).toHaveFocus());
  fireEvent.click(trigger);
  const slackMenu = await screen.findByRole("region", { name: "Slack" });
  expect(await within(slackMenu).findByText("1 configured")).toBeVisible();
  expect(trigger).toHaveTextContent("1");
  expect(server.requests.filter((request) => request === `GET ${CONNECTIONS}`)).toHaveLength(2);
  fireEvent.click(within(slackMenu).getByRole("button", { name: "Open" }));
  slack = await screen.findByRole("region", { name: "Slack connections" });
  await within(slack).findByText("#project-updates");
  fireEvent.click(within(slack).getByText("Connection details", { exact: true }));
  expect(within(slack).getByRole("link", { name: "Open watcher" })).toHaveAttribute(
    "href",
    "/tasks/watcher-task",
  );
  fireEvent.click(within(slack).getByRole("button", { name: "Pause #project-updates" }));
  await within(slack).findByText("Paused");
  expect(server.links[0].desired_state).toBe("paused");
  fireEvent.click(within(slack).getByRole("button", { name: "Resume #project-updates" }));
  await within(slack).findByText("Active");
  expect(server.links[0].desired_state).toBe("active");
  expect(within(slack).queryByRole("button", { name: /Repair/ })).not.toBeInTheDocument();
  expect(within(slack).queryByText("Needs repair")).not.toBeInTheDocument();
  expect(within(slack).queryByRole("button", { name: "Link channel" })).toBeNull();
  fireEvent.click(within(slack).getByRole("button", { name: "Disconnect #project-updates" }));
  await within(slack).findByText("No connections configured.");
  expect(server.links).toEqual([]);
  expect(server.requests.some((request) => request.endsWith("/repair"))).toBe(false);
  fireEvent.change(channel(), {
    target: { value: "https://app.slack.com/client/T0123ABCD/C0123ABCD" },
  });
  fireEvent.click(within(slack).getByRole("button", { name: "Link channel" }));
  expect(await within(slack).findByText("C0123ABCD")).toBeVisible();
  expect(server.links[0]).toMatchObject({ channel_id: "C0123ABCD", team_id: "T0123ABCD" });
  expect(within(slack).queryByRole("button", { name: "Link channel" })).toBeNull();
  fireEvent.click(within(slack).getByRole("button", { name: "Disconnect C0123ABCD" }));
  await within(slack).findByText("No connections configured.");
  fireEvent.change(channel(), {
    target: { value: "https://app.slack.com/client/T0123ABCD/C0123ABCD" },
  });
  fireEvent.change(workspace(), { target: { value: "T0789IJKL" } });
  fireEvent.change(channel(), {
    target: { value: "https://example.slack.com/archives/C0789IJKL" },
  });
  expect(channel()).toHaveValue("C0789IJKL");
  expect(workspace()).toHaveValue("T0789IJKL");
  fireEvent.change(channel(), { target: { value: "G0987MNOP" } });
  fireEvent.click(within(slack).getByRole("button", { name: "Link channel" }));
  expect(await within(slack).findByText("G0987MNOP")).toBeVisible();
  expect(server.links[0]).toMatchObject({ channel_id: "G0987MNOP", team_id: "T0789IJKL" });
  server.refuseLinks = true;
  await act(() => client.invalidateQueries({ queryKey: factoryKeys.slackLinks(PROJECT_ID) }));
  expect(await within(slack).findByRole("alert")).toHaveTextContent(
    "Couldn't load connection details.",
  );
  expect(within(slack).getByText("G0987MNOP")).toBeVisible();
  server.refuseLinks = false;
  fireEvent.click(within(slack).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(within(slack).queryByRole("alert")).toBeNull());
  fireEvent.click(within(slack).getByRole("button", { name: "Disconnect G0987MNOP" }));
  await within(slack).findByText("No connections configured.");
  server.claimedChannel = true;
  fireEvent.change(channel(), { target: { value: "C0CLAIMED" } });
  fireEvent.click(within(slack).getByRole("button", { name: "Link channel" }));
  expect(await within(slack).findByRole("alert")).toHaveTextContent(
    "Channel belongs to another project",
  );
  expect(channel()).toHaveValue("C0CLAIMED");
  expect(server.links).toHaveLength(0);
});

// Opt-in failures must stay visible without starting Slack reads, then recover on explicit retry.
it.each([
  { enabled: false, betaAvailable: true, unavailable: false },
  { enabled: true, betaAvailable: false, unavailable: false },
  { enabled: true, betaAvailable: true, unavailable: true },
])("gates Slack channels with Factory=$enabled and beta=$betaAvailable", async (gates) => {
  // Both project opt-in and beta availability must gate the section before its first Slack request.
  const server = serve(gates);
  await resolveIdentity();
  if (gates.unavailable) {
    let releaseSettings!: () => void;
    server.settingsGate = new Promise<void>((resolve) => {
      releaseSettings = resolve;
    });
    mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
    fireEvent.click(screen.getByRole("button", { name: "Connections" }));
    fireEvent.click(
      within(await screen.findByRole("region", { name: "Slack" })).getByRole("button", {
        name: "Open",
      }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent("Loading connections");
    expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
    server.refuseSettings = true;
    await act(async () => releaseSettings());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load connection details. Please retry.",
    );
    expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
    server.refuseSettings = false;
    server.settingsGate = null;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No connections configured.")).toBeVisible();
    return;
  }
  const { client } = mount(<SettingsView />, undefined, CONNECTIONS_INFO);
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  fireEvent.click(await screen.findByRole("button", { name: "Connections" }));
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
      name: "Open",
    }),
  );
  expect(await screen.findByRole("dialog", { name: "Connections · Slack" })).toBeVisible();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(toggle).toHaveAttribute("aria-checked", String(gates.enabled));
  expect(screen.queryByRole("region", { name: "Slack connections" })).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("Slack channel management is unavailable");
  expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);

  if (!gates.betaAvailable) return;
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).toBeChecked());
  await openSlackConnections();
  await screen.findByText("No connections configured.");
  expect(toggle).toBeChecked();
  // Another browser can opt the project out while Connections remains open.
  server.enabled = false;
  await act(() => client.invalidateQueries({ queryKey: factoryKeys.optIn(PROJECT_ID) }));
  await waitFor(() => expect(toggle).not.toBeChecked());
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByRole("region", { name: "Slack connections" })).toBeNull();
  expect(server.enabled).toBe(false);
});

function slackLink(id: string, channelId: string, name: string | null): SlackLink {
  return {
    id,
    channel_id: channelId,
    team_id: "T0WORK",
    channel_name: name,
    linked_by: "owner@example.com",
    linked_at: 1,
    ...REPLIES,
  };
}

// The owner's save sends the boxes as set; the page then shows the server's reply, or its last
// values when the save is refused.
it("saves Slack reply settings and shows what the server stored", async () => {
  const server = serve({
    links: [
      {
        ...slackLink("channel-link", "C0123ABCD", "project-updates"),
        manager_state: "active",
        ask_ticket_link: true,
        post_as_bot: true,
        post_as_bot_available: true,
      },
    ],
  });
  mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
  const settings = await openSlackConnections();
  fireEvent.click(await within(settings).findByText("Connection details", { exact: true }));
  const box = (name: string) => within(settings).getByRole("checkbox", { name });
  const save = () =>
    fireEvent.click(
      within(settings).getByRole("button", { name: "Save reply settings for #project-updates" }),
    );
  server.refuseReplySettings = true;
  fireEvent.click(box("Allow Lead to reply"));
  save();
  expect(await within(settings).findByRole("alert")).toHaveTextContent(
    "Not saved: Reply settings changed",
  );
  expect(box("Allow Lead to reply")).toBeChecked();
  server.refuseReplySettings = false;
  fireEvent.click(box("Allow Lead to reply"));
  for (const name of ["Ask Lead to post link to Factory ticket", "Post as @omni"]) {
    expect(box(name)).toBeDisabled();
    expect(box(name)).toBeChecked();
  }
  save();
  await waitFor(() => expect(box("Post as @omni")).not.toBeChecked());
  expect(box("Ask Lead to post link to Factory ticket")).not.toBeChecked();
  expect(box("Allow Lead to reply")).not.toBeChecked();
  expect(within(settings).queryByRole("alert")).toBeNull();
  const sent = { allow_lead_reply: false, ask_ticket_link: true, post_as_bot: true };
  expect(server.calls.filter((call) => call.method === "PUT")).toEqual([
    expect.objectContaining({ path: `${LINKS}/channel-link/reply-settings`, body: sent }),
    expect.objectContaining({ path: `${LINKS}/channel-link/reply-settings`, body: sent }),
  ]);
  expect(server.linkQueries).toHaveLength(1);
});

it("hides reply settings when an older server omits them", async () => {
  const link = slackLink("channel-link", "C0123ABCD", "project-updates");
  const rule = connectionRule("jira");
  for (const row of [link, rule]) {
    for (const key of ["allow_lead_reply", "ask_ticket_link", "post_as_bot"]) {
      Reflect.deleteProperty(row, key);
    }
  }
  const server = serve({ links: [link] });
  server.ruleRows = [rule];
  mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
  const slack = await openSlackConnections();
  fireEvent.click(await within(slack).findByText("Connection details", { exact: true }));
  expect(within(slack).queryByRole("group", { name: "Lead replies" })).toBeNull();
  expect(within(slack).queryByRole("button", { name: /Save reply settings/ })).toBeNull();
  fireEvent.keyDown(screen.getByRole("dialog", { name: "Connections · Slack" }), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Jira" })).findByRole("button", {
      name: "Open",
    }),
  );
  const jira = await screen.findByRole("dialog", { name: "Connections · Jira" });
  await within(jira).findByText(rule.source_label);
  fireEvent.click(within(jira).getByText("Connection details", { exact: true }));
  expect(within(jira).queryByRole("group", { name: "Lead replies" })).toBeNull();
  expect(within(jira).queryByRole("button", { name: /Save reply settings/ })).toBeNull();
  expect(server.calls.filter((call) => call.method === "PUT")).toEqual([]);
});

// A failed provision must remain repairable without losing an accepted Pause.
it("repairs failed provisioning without losing Pause", async () => {
  const current = {
    ...slackLink("link_failed", "C0FAILED", "repair-failed"),
    manager_task_id: "original-task",
    created_manager_task_id: "original-task",
    desired_state: "paused" as const,
    manager_state: "needs_repair" as const,
  };
  const server = serve({ links: [current], repairFails: true });
  mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
  await openSlackConnections();
  await screen.findByText("#repair-failed");
  fireEvent.click(screen.getByRole("button", { name: "Repair #repair-failed" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Repair unavailable");
  expect(screen.getByText("#repair-failed")).toBeVisible();
  expect(screen.getByRole("button", { name: "Repair #repair-failed" })).toBeEnabled();
  server.repairFails = false;
  fireEvent.click(screen.getByRole("button", { name: "Repair #repair-failed" }));
  await screen.findByText("Paused");
  expect(server.links[0].desired_state).toBe("paused");
  expect(screen.getByRole("link", { name: "Open watcher" })).toHaveAttribute(
    "href",
    "/tasks/repaired-watcher",
  );
  expect(server.calls.filter((request) => /^(PATCH|DELETE)$/.test(request.method))).toEqual([]);
});

// Link refuses a remote Lead only for clients that send the replay header; others get the
// saved link with Needs repair. Repair refuses every client.
describe("Slack manager replica routing", () => {
  it.each(["link", "repair"])("retries %s once on its owner's host", async (action) => {
    const recorded = serve({
      routingRefusals: 1,
      links:
        action === "repair"
          ? [{ ...slackLink("one", "C0FIRST", null), manager_state: "needs_repair" }]
          : [],
    }).calls;
    mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
    await openSlackConnections();
    if (action === "repair")
      fireEvent.click(await screen.findByRole("button", { name: "Repair C0FIRST" }));
    else {
      fireEvent.change(await screen.findByRole("textbox", { name: "Channel link or ID" }), {
        target: { value: "C0FIRST" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Link channel" }));
    }
    await waitFor(() => expect(recorded.filter((call) => call.method === "POST")).toHaveLength(2));
    const posts = recorded.filter((call) => call.method === "POST");
    expect(posts[1].sliceKey).toBe("owner-host");
    expect(posts[1].body).toEqual(posts[0].body);
    expect(posts.map((call) => call.replay)).toEqual(["1", "1"]);
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("shows a moved-host message after the second refusal without a loop", async () => {
    const recorded = serve({ routingRefusals: 3 }).calls;
    mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
    await openSlackConnections();
    fireEvent.change(await screen.findByRole("textbox", { name: "Channel link or ID" }), {
      target: { value: "C0FIRST" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Link channel" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Your host just moved; try again.");
    expect(recorded.filter((call) => call.method === "POST")).toHaveLength(2);
  });
});

// A mixed-provider journey guards lost failure reasons and recovery through real HTTP adapters.
it("keeps mixed PR links usable while GitLab status fails and recovers", async () => {
  const server = serve();
  const publicMr = "https://gitlab.com/team/app/-/merge_requests/1";
  const privateMr = "https://gitlab.com/team/app/-/merge_requests/2";
  const brokenMr = "https://gitlab.example.test/team/nested/app/-/merge_requests/3";
  server.outputs = [PR, publicMr, privateMr, brokenMr].map((url) => ({ url }));
  const open = {
    state: "OPEN" as const,
    is_draft: false,
    merge_state_status: null,
    checks: { failing: 0, pending: 0, total: 0 },
  };
  server.statuses = [
    { ...open, url: PR },
    { ...open, url: publicMr, pipeline: { status: "manual" } },
    { url: privateMr, availability: "unavailable", reason: "inaccessible" },
    { url: brokenMr, availability: "unavailable", reason: "timeout" },
  ];
  await resolveIdentity();
  mount(<TicketView />);
  const region = await screen.findByRole("region", { name: "Pull requests" });
  expect(await within(region).findByText("Pipeline manual")).toBeVisible();
  const links = within(region).getAllByRole("link");
  expect(links.map((link) => link.getAttribute("href"))).toEqual(
    server.outputs.map(({ url }) => url),
  );
  expect(links[2]).toHaveTextContent("Unavailable: private or no access");
  expect(links[2]).not.toHaveTextContent("Open");
  expect(links[3]).toHaveTextContent("Status unavailable: timed out.");
  server.statuses[3] = { ...open, url: brokenMr, pipeline: { status: "success" } };
  fireEvent.click(within(region).getByRole("button", { name: `Retry status for ${brokenMr}` }));
  expect(await within(region).findByText("Pipeline success")).toBeVisible();
  expect(within(region).queryByText("Status unavailable: timed out.")).not.toBeInTheDocument();
  expect(within(region).getByText("Unavailable: private or no access")).toBeVisible();
});

const WATCHER_PROVIDERS = ["slack", "jira", "linear", "github", "pagerduty"] as const;
function managedWatcherRow(provider: (typeof WATCHER_PROVIDERS)[number]) {
  const prompt = encodeTriggerPrompt(
    {
      source: provider,
      ...emptyTriggerFields(provider),
      factoryTarget: { projectId: PROJECT_ID, bindingId: "a".repeat(32) },
      scope: "demo",
      instructions: "Triage demo requests.",
      worker: { placement: "same_host", agentId: null, model: "", effort: "", permissionMode: "" },
    },
    { sessionLink: "https://example.com/c/demo" },
  );
  return {
    ...sourceAutomation(),
    id: "managed-watcher",
    name: "Demo watcher",
    prompt,
    timezone: "UTC",
    created_at: 1,
    updated_at: 2,
    viewer_role: "owner",
    managed_by: {
      kind: provider === "slack" ? "slack_binding" : "connection_rule",
      provider,
      project_id: PROJECT_ID,
      connection_id: "connection-1",
      watcher: "current",
      slack_channel_id: provider === "slack" ? "C0DEMO" : null,
      run_blocked_reason: "Manage this watcher from Connections.",
    },
  };
}
function watcherPage() {
  return (
    <SidebarDataProvider>
      <Routes>
        <Route path="/tasks" element={<TasksPage />} />
        <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
        <Route path="/projects/:projectName" element={<BoardView />} />
      </Routes>
    </SidebarDataProvider>
  );
}
function inOrder<Value>(values: readonly Value[], visit: (value: Value) => Promise<void>) {
  return values.reduce((previous, value) => previous.then(() => visit(value)), Promise.resolve());
}

it.each([
  ...WATCHER_PROVIDERS.flatMap((provider) =>
    (["menu", "detail"] as const).flatMap((surface) =>
      (["active", "paused"] as const).flatMap((state) =>
        ["verified", "unverified"].map((ownership) => ({
          provider,
          surface,
          state,
          ownership,
          viewerRole: "owner",
        })),
      ),
    ),
  ),
  {
    provider: "jira" as const,
    surface: "context" as const,
    state: "active",
    ownership: "verified",
    viewerRole: "owner",
  },
  ...["verified", "unverified"].map((ownership) => ({
    provider: "jira" as const,
    surface: "detail" as const,
    state: "active",
    ownership,
    viewerRole: "viewer",
  })),
  ...(["menu", "context"] as const).map((surface) => ({
    provider: "jira" as const,
    surface,
    state: "active",
    ownership: "verified",
    viewerRole: "viewer",
  })),
])(
  "locks $ownership $provider actions on $surface for $viewerRole when $state without extra reads",
  async ({ provider, surface, state, ownership, viewerRole }) => {
    const server = serve();
    const user = userEvent.setup();
    const row = managedWatcherRow(provider);
    server.taskRows = [
      {
        ...row,
        state,
        viewer_role: viewerRole,
        managed_by: ownership === "unverified" ? { kind: "unverified" } : row.managed_by,
      },
    ];
    const detail = surface === "detail";
    server.links = [slackLink("connection-1", "C0DEMO", "demo")];
    if (provider !== "slack") server.ruleRows = [connectionRule(provider, viewerRole === "owner")];
    await resolveIdentity();
    const view = mount(watcherPage(), detail ? "/tasks/managed-watcher" : "/tasks", {
      ...CONNECTIONS_INFO,
      scheduled_task_clone: true,
      scheduled_task_sharing: true,
      single_user: false,
      sharing_mode: "on",
      features: { ...CONNECTIONS_INFO.features, quick_pick_palette: true },
    });
    await screen.findByTestId(detail ? "task-detail-page" : "scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    if (viewerRole === "owner")
      view.client.setQueryData(projectByIdKey(PROJECT_ID), { id: PROJECT_ID, name: "Payments" });
    screen
      .queryAllByText(/This automation is (run|managed) by/)
      .forEach((node) => expect(node).not.toBeVisible());
    expect(screen.queryByTestId("task-detail-clone")).toBeNull();
    const before = server.requests.length;
    if (surface === "context") fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
    else if (!detail) fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    screen
      .queryAllByText(/This automation is (run|managed) by/)
      .forEach((node) => expect(node).not.toBeVisible());
    if (ownership === "unverified") expect(screen.queryByText("Manage in Connections")).toBeNull();
    const actions = [
      "edit",
      "delete",
      "pause-toggle",
      "run-now",
      "share",
      ...(!detail ? ["clone"] : []),
    ];
    await inOrder(actions, async (action) => {
      const control = screen.getByTestId(`${detail ? "task-detail" : "task"}-${action}`);
      if (detail) expect(control).toBeDisabled();
      else expect(control).toHaveAttribute("aria-disabled", "true");
      if (
        !detail &&
        ["jira", "slack"].includes(provider) &&
        ownership === "verified" &&
        action === "edit"
      ) {
        control.focus();
        expect(control).toHaveAccessibleDescription(
          viewerRole === "owner"
            ? `This automation is run by the project's ${triggerServiceName(provider)} connection. Use Connections to pause, resume, repair or disconnect it.`
            : `This automation is run by the project's ${triggerServiceName(provider)} connection. Ask the project owner to manage it.`,
        );
      }
      const target = detail ? control.parentElement! : control;
      await user.click(target);
      expect(await screen.findByRole("tooltip")).toBeVisible();
      if (viewerRole !== "owner" && action === "run-now") {
        expect(screen.getByRole("tooltip")).toHaveTextContent(
          "Ask the project owner to manage it.",
        );
        expect(screen.getByRole("tooltip")).not.toHaveTextContent("Connections");
      }
      if (ownership === "unverified" && viewerRole === "owner")
        expect(screen.getByRole("tooltip")).toHaveTextContent(MANAGED_CONNECTION_MESSAGE);
      await user.keyboard("{Escape}");
      if (
        provider === "jira" &&
        ownership === "verified" &&
        state === "active" &&
        viewerRole === "owner"
      ) {
        await inOrder(["{Enter}", " "], async (key) => {
          target.focus();
          await user.keyboard(key);
          expect(await screen.findByRole("tooltip")).toBeVisible();
          await user.keyboard("{Escape}");
        });
      }
    });
    if (!detail) await user.keyboard("{Escape}");
    const commands = registeredPaletteCommands().filter(
      (command) =>
        command.id.startsWith(detail ? "automation." : "automations-list.") &&
        /(?:Edit|Pause|Resume|Share|Clone|Run)/.test(command.label),
    );
    expect(commands.length).toBeGreaterThan(0);
    commands.forEach((command) => {
      expect(command.availability?.available).toBe(false);
      act(() => command.run());
    });
    expect(screen.queryByTestId("task-name-input")).toBeNull();
    expect(server.requests.slice(before)).toEqual([]);
    expect(server.requests.filter((request) => request.includes("/slack/links"))).toEqual([]);
    expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
    if (
      viewerRole === "owner" &&
      ownership === "verified" &&
      state === "active" &&
      ["menu", "detail"].includes(surface)
    ) {
      if (!detail) fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
      const link = await screen.findByText("Manage in Connections");
      await user.click(link);
      const connectionDialog = await screen.findByRole("dialog", {
        name: `Connections · ${triggerServiceName(provider)}`,
      });
      const title = await within(connectionDialog).findByText(
        provider === "slack" ? "#demo" : `Demo ${provider} connection-1`,
      );
      expect(title.closest("li")).toHaveAttribute("data-selected", "true");
    }
  },
);

it.each(
  WATCHER_PROVIDERS.flatMap((provider) =>
    ["omitted", "null"].map((ownership) => ({ provider, ownership })),
  ),
)(
  "leaves $provider with $ownership ownership editable without connection-detail reads",
  async ({ provider, ownership }) => {
    const server = serve();
    const { managed_by: _managed, ...row } = managedWatcherRow(provider);
    server.taskRows = [{ ...row, ...(ownership === "null" ? { managed_by: null } : {}) }];
    const view = mount(watcherPage(), "/tasks", CONNECTIONS_INFO);
    await screen.findByTestId("scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    expect(screen.getByTestId("task-edit")).not.toHaveAttribute("aria-disabled");
    fireEvent.click(screen.getByTestId("task-edit"));
    expect(await screen.findByTestId("task-name-input")).toHaveValue("Demo watcher");
    expect(server.requests).not.toContain(`GET ${LINKS}`);
    expect(server.ruleQueries).toHaveLength(0);
  },
);

it("treats a future ownership kind as unverified without adding detail controls", async () => {
  const server = serve();
  server.taskRows = [{ ...managedWatcherRow("jira"), managed_by: { kind: "future" } }];
  mount(watcherPage(), "/tasks/managed-watcher", CONNECTIONS_INFO);
  const edit = await screen.findByTestId("task-detail-edit");
  expect(edit).toBeDisabled();
  expect(screen.queryByTestId("task-detail-clone")).toBeNull();
  const user = userEvent.setup();
  await user.click(edit.parentElement!);
  expect(await screen.findByText(MANAGED_CONNECTION_MESSAGE)).toBeVisible();
  expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
});

it.each(["clone", "share"])(
  "shows a server-refused %s when Factory is off and ownership is omitted",
  async (action) => {
    const server = serve();
    const { managed_by: _managed, ...row } = managedWatcherRow("slack");
    server.taskRows = [{ ...row, session_mode: "new" }];
    const message =
      action === "clone" ? "Slack managers cannot be cloned" : "Slack managers must remain private";
    server.cloneConflict = message;
    server.shareConflict = message;
    await resolveIdentity();
    const view = mount(
      <>
        {watcherPage()}
        <Toaster />
      </>,
      "/tasks",
      {
        ...CONNECTIONS_INFO,
        scheduled_task_clone: true,
        scheduled_task_sharing: true,
        single_user: false,
        sharing_mode: "on",
        features: { ...CONNECTIONS_INFO.features, factory: false },
      },
    );
    await screen.findByTestId("scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    fireEvent.click(screen.getByTestId(`task-${action}`));
    if (action === "share") {
      const dialog = await screen.findByRole("dialog", { name: "Share this automation" });
      fireEvent.change(within(dialog).getByPlaceholderText("alice@example.com"), {
        target: { value: "reader@example.com" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Grant" }));
      expect(await within(dialog).findByText(message)).toBeVisible();
    } else
      expect(await screen.findByText(`Couldn't clone the automation: ${message}`)).toBeVisible();
  },
);

// Run eligibility comes from the response, but a later server refusal remains authoritative.
it.each(["detail", "menu", "project"])(
  "shows a managed run refusal from %s after an eligible watcher changes on the server",
  async (surface) => {
    const server = serve();
    const row = managedWatcherRow("jira");
    server.taskRows = [{ ...row, managed_by: { ...row.managed_by, run_blocked_reason: null } }];
    mount(
      <>
        {surface === "project" ? (
          <FactoryProjectAutomations
            projectId={PROJECT_ID}
            projectName="Payments"
            owner
            focusOnOpen={false}
            onClose={() => {}}
          />
        ) : (
          watcherPage()
        )}
        <Toaster />
      </>,
      surface === "detail" ? "/tasks/managed-watcher" : "/tasks",
      CONNECTIONS_INFO,
    );
    if (surface !== "detail") {
      await screen.findByTestId("scheduled-task-row");
      fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    }
    const run = await screen.findByTestId(
      surface === "detail" ? "task-detail-run-now" : "task-run-now",
    );
    expect(run).toBeEnabled();
    fireEvent.click(run);
    expect(await screen.findByText(server.runConflict)).toBeVisible();
  },
);

// Ownership wording must not tell collaborators to manage the connection themselves.
it("tells a watcher viewer to ask the project owner", async () => {
  const server = serve();
  server.taskRows = [{ ...managedWatcherRow("jira"), viewer_role: "viewer" }];
  mount(watcherPage(), "/tasks/managed-watcher", CONNECTIONS_INFO);
  const edit = await screen.findByTestId("task-detail-edit");
  await userEvent.click(edit.parentElement!);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Ask the project owner to manage it.",
  );
  expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
});

// Unavailable features must stay absent even when ownership locks other actions.
it("hides watcher Share and Clone when their features are disabled", async () => {
  const server = serve();
  server.taskRows = [managedWatcherRow("jira")];
  await resolveIdentity();
  const view = mount(watcherPage(), "/tasks", {
    ...CONNECTIONS_INFO,
    scheduled_task_sharing: false,
    scheduled_task_clone: false,
  });
  await screen.findByTestId("scheduled-task-row");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
  expect(screen.queryByTestId("task-share")).toBeNull();
  expect(screen.queryByTestId("task-clone")).toBeNull();
});

function connectionRule(
  provider: ConnectionRuleProvider,
  owner = true,
  id = "connection-1",
  action: WatcherAction = "repair_watcher",
): ConnectionRule {
  const row = {
    object: "project.connection_rule" as const,
    id,
    project_id: PROJECT_ID,
    provider,
    source_label: `Demo ${provider} ${id}`,
    desired_state: "paused",
    health: { state: action === "delivery_recovery" ? "lead_not_started" : "needs_repair" },
    events: ["pr_opened", "updated"],
    can_manage: false as const,
    ...REPLIES,
  };
  return owner
    ? {
        ...row,
        can_manage: true,
        health: { state: row.health.state, action },
      }
    : row;
}

it.each(
  (["jira", "linear", "github", "pagerduty"] as const).flatMap((provider) =>
    [true, false].map((owner) => ({ provider, owner })),
  ),
)("opens compact $provider rules on demand, owner=$owner", async ({ provider, owner }) => {
  const server = serve();
  server.permissionLevel = owner ? LEVEL_MANAGE : LEVEL_READ;
  const rule = connectionRule(provider, owner);
  rule.ask_ticket_link = true;
  const healthy = connectionRule(provider, owner, "healthy");
  healthy.health = healthy.can_manage ? { state: "healthy", action: null } : { state: "healthy" };
  healthy.desired_state = "active";
  const paused = connectionRule(provider, owner, "paused");
  paused.health = paused.can_manage ? { state: "paused", action: null } : { state: "paused" };
  server.ruleRows =
    provider === "jira"
      ? [
          rule,
          healthy,
          paused,
          connectionRule(provider, owner, "reconnect", "reconnect_account"),
          connectionRule(provider, owner, "delivery", "delivery_recovery"),
        ]
      : [rule];
  const view = mount(
    <>
      <CurrentRoute />
      <Link to={projectConnectionPath("Payments", PROJECT_ID, provider, "missing")}>
        Open missing connection
      </Link>
      <FactoryConnectionsMenu
        projectId={PROJECT_ID}
        projectName="Payments"
        initialStage={STAGES[0]}
        owner={owner}
      />
    </>,
    owner
      ? undefined
      : `${projectConnectionPath("Payments", PROJECT_ID, provider, rule.id)}&session=keep`,
    CONNECTIONS_INFO,
  );
  const trigger = screen.getByLabelText("Connections", { selector: "button" });
  if (owner) {
    expect(server.ruleQueries).toHaveLength(0);
    fireEvent.click(trigger);
    const region = await screen.findByRole("region", {
      name: triggerServiceName(provider),
    });
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(server.requests).toEqual([`GET ${CONNECTIONS}`]);
    expect(screen.getAllByRole("button", { name: "Open" })).toHaveLength(4);
    expect(server.ruleQueries).toHaveLength(0);
    fireEvent.click(within(region).getByRole("button", { name: "Open" }));
  }
  const name = `Connections · ${triggerServiceName(provider)}`;
  const connectionPage = await screen.findByRole("dialog", { name });
  expect(within(connectionPage).getByText(name, { exact: true })).toBeVisible();
  await waitFor(() =>
    expect(screen.queryByRole("heading", { name: "Connections", hidden: true })).toBeNull(),
  );
  const title = await within(connectionPage).findByText(rule.source_label);
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  const row = within(title.closest("li")!);
  if (!owner) expect(title.closest("li")).toHaveAttribute("data-selected", "true");
  expect(server.ruleQueries.map((query) => [query.get("provider"), query.get("limit")])).toEqual([
    [provider, "50"],
  ]);
  expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
  expect(!!within(connectionPage).queryByRole("button", { name: "Set up automation" })).toBe(owner);
  if (owner)
    expect(within(connectionPage).getByRole("link", { name: "Account settings" })).toHaveAttribute(
      "href",
      provider === "github" ? "/settings/integrations" : "/settings/mcp",
    );
  // Each rule shares Slack's reply group; the browser sends the boxes exactly as set.
  expect(row.getByText("Events: PR opened, Updated")).not.toBeVisible();
  fireEvent.click(row.getByText("Connection details", { exact: true }));
  const box = (label: string) => row.getByRole("checkbox", { name: label });
  const ask = "Ask Lead to post link to Factory ticket";
  expect(box("Allow Lead to reply")).toBeChecked();
  expect(box(ask)).toBeChecked();
  expect(row.queryByRole("checkbox", { name: "Post as @omni" })).toBeNull();
  if (owner) {
    fireEvent.click(box("Allow Lead to reply"));
    expect(box(ask)).toBeDisabled();
    expect(box(ask)).toBeChecked();
    fireEvent.click(
      row.getByRole("button", { name: `Save reply settings for ${rule.source_label}` }),
    );
    await waitFor(() => expect(box(ask)).not.toBeChecked());
    expect(box("Allow Lead to reply")).not.toBeChecked();
    expect(server.calls.filter((call) => call.method === "PUT")).toMatchObject([
      {
        path: `${PROJECT}/connections/rules/${rule.id}/reply-settings`,
        body: { allow_lead_reply: false, ask_ticket_link: true },
      },
    ]);
    expect(Object.keys(server.calls.at(-1)!.body as object)).toHaveLength(2);
    expect(server.ruleQueries).toHaveLength(1);
  } else {
    for (const checkbox of row.getAllByRole("checkbox")) expect(checkbox).toBeDisabled();
    expect(row.queryByRole("button", { name: /Save reply settings/ })).toBeNull();
  }
  // Row states, disclosure and refresh rules are shared; Jira covers them once.
  if (provider !== "jira") return;
  expect(within(connectionPage).queryByText(/Connect a host/)).toBeNull();
  expect(row.getByText("Paused · Needs repair")).toBeVisible();
  expect(within(connectionPage).getByText("Active")).toBeVisible();
  expect(within(connectionPage).getByText("Paused", { exact: true })).toBeVisible();
  expect(row.getByText("Events: PR opened, Updated")).toBeVisible();
  expect(row.queryByText(/Destination/)).toBeNull();
  if (owner) {
    expect(
      within(connectionPage).getByText("Reconnect the account that set up this connection."),
    ).toBeVisible();
    expect(
      within(connectionPage).getByText("Start the project's Lead so events can be delivered."),
    ).toBeVisible();
  }
  expect(within(connectionPage).queryByText(/needs_repair|repair_watcher/)).toBeNull();
  const now = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 31_000);
  try {
    await act(async () => {
      focusManager.setFocused(false);
      onlineManager.setOnline(false);
      focusManager.setFocused(true);
      onlineManager.setOnline(true);
    });
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(server.ruleQueries).toHaveLength(1);
  } finally {
    now.mockRestore();
    focusManager.setFocused(undefined);
    onlineManager.setOnline(true);
  }
  fireEvent.keyDown(connectionPage, { key: "Escape" });
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  if (!owner) {
    expect(
      Object.fromEntries(
        new URLSearchParams(screen.getByLabelText("Current route").textContent ?? ""),
      ),
    ).toEqual({ projectId: PROJECT_ID, session: "keep" });
  }
  expect(screen.queryByLabelText(`${triggerServiceName(provider)} connection rules`)).toBeNull();
  fireEvent.click(trigger);
  fireEvent.click(
    await within(screen.getByRole("region", { name: triggerServiceName(provider) })).findByRole(
      "button",
      { name: "Open" },
    ),
  );
  const reopened = await screen.findByRole("dialog", { name });
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(server.ruleQueries).toHaveLength(1);
  fireEvent.click(within(reopened).getByRole("button", { name: "Close" }));
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(screen.queryByLabelText(`${triggerServiceName(provider)} connection rules`)).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "Open missing connection" }));
  expect(await screen.findByText("This connection isn’t in the loaded list.")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("shows a rule the summary doesn't list, and keeps its first page while retrying the cursor", async () => {
  const server = serve();
  server.rulePageSize = 1;
  expect(server.connections.sources).toEqual([]);
  server.ruleRows = [
    connectionRule("jira"),
    connectionRule("linear"),
    connectionRule("jira", true, "connection-2"),
  ];
  const view = mount(
    <ConnectionsView />,
    projectConnectionPath("Payments", PROJECT_ID, "jira", "connection-2"),
    CONNECTIONS_INFO,
    {
      retry: 3,
    },
  );
  const connectionPage = await screen.findByRole("dialog", { name: "Connections · Jira" });
  await within(connectionPage).findByText("Demo jira connection-1");
  expect(within(connectionPage).queryByText(/Connect a host, then repair/)).toBeNull();
  expect(within(connectionPage).getByText("Paused · Needs repair")).toBeVisible();
  expect(within(connectionPage).queryByText("Demo jira connection-2")).toBeNull();
  expect(
    within(connectionPage).getByText("This connection isn’t in the loaded list."),
  ).toBeVisible();
  expect(server.ruleQueries).toHaveLength(1);
  server.ruleFailureAfter = "cursor:connection-1";
  fireEvent.click(within(connectionPage).getByRole("button", { name: "Show more" }));
  expect(
    await within(connectionPage).findByRole("alert", {}, { timeout: 15_000 }),
  ).toHaveTextContent("Couldn't load connection details.");
  expect(within(connectionPage).getByText("Demo jira connection-1")).toBeVisible();
  expect(server.ruleQueries).toHaveLength(2);
  expect(within(connectionPage).getByRole("button", { name: "Retry" })).toBeVisible();
  server.ruleFailureAfter = undefined;
  fireEvent.click(within(connectionPage).getByRole("button", { name: "Retry" }));
  const selected = await within(connectionPage).findByText("Demo jira connection-2");
  expect(selected).toBeVisible();
  expect(selected.closest("li")).toHaveAttribute("data-selected", "true");
  expect(
    within(connectionPage).queryByText("This connection isn’t in the loaded list."),
  ).toBeNull();
  expect(within(connectionPage).getAllByRole("listitem")).toHaveLength(2);
  expect(server.ruleQueries.map((query) => query.get("after"))).toEqual([
    null,
    "cursor:connection-1",
    "cursor:connection-1",
  ]);
  expect(within(connectionPage).queryByRole("button", { name: "Show more" })).toBeNull();
  fireEvent.keyDown(connectionPage, { key: "Escape" });
  const trigger = screen.getByRole("button", { name: "Connections" });
  await waitFor(() => expect(trigger).toHaveFocus());
  view.client.removeQueries({ queryKey: factoryKeys.connectionRules(PROJECT_ID, "jira") });
  let releaseJira!: () => void;
  server.ruleGate = new Promise<void>((resolve) => {
    releaseJira = resolve;
  });
  server.ruleGateProvider = "jira";
  fireEvent.click(trigger);
  fireEvent.click(
    await within(screen.getByRole("region", { name: "Jira" })).findByRole("button", {
      name: "Open",
    }),
  );
  const waiting = await screen.findByRole("dialog", { name: "Connections · Jira" });
  expect(within(waiting).getByRole("status")).toHaveTextContent("Loading connections…");
  await waitFor(() => expect(server.ruleQueries).toHaveLength(4));
  fireEvent.keyDown(waiting, { key: "Escape" });
  await waitFor(() => expect(trigger).toHaveFocus());
  fireEvent.click(trigger);
  fireEvent.click(
    await within(screen.getByRole("region", { name: "Linear" })).findByRole("button", {
      name: "Open",
    }),
  );
  const linear = await screen.findByRole("dialog", { name: "Connections · Linear" });
  expect(await within(linear).findByText("Demo linear connection-1")).toBeVisible();
  await act(async () => {
    releaseJira();
    await server.ruleGate;
  });
  expect(within(linear).getByText("Demo linear connection-1")).toBeVisible();
  expect(within(linear).queryByText("Demo jira connection-1")).toBeNull();
  expect(within(linear).queryByText("Demo jira connection-2")).toBeNull();
  expect(server.ruleQueries.slice(-2).map((query) => query.get("provider"))).toEqual([
    "jira",
    "linear",
  ]);
}, 30_000);

it.each(["slack", "jira"] as const)(
  "shares loading, empty, error and Unknown states for %s",
  async (provider) => {
    const server = serve();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    if (provider === "slack") server.settingsGate = gate;
    else {
      server.ruleGate = gate;
      server.ruleGateProvider = provider;
    }
    const view = mount(
      <ConnectionsView />,
      projectConnectionPath("Payments", PROJECT_ID, provider, "missing"),
      CONNECTIONS_INFO,
    );
    const connectionPage = await screen.findByRole("dialog", {
      name: `Connections · ${triggerServiceName(provider)}`,
    });
    expect(within(connectionPage).getByRole("status")).toHaveTextContent("Loading connections…");
    expect(
      within(connectionPage).queryByText("This connection isn’t in the loaded list."),
    ).toBeNull();
    await act(async () => {
      release();
      await gate;
    });
    expect(await within(connectionPage).findByText("No connections configured.")).toBeVisible();
    const key =
      provider === "slack"
        ? factoryKeys.slackLinks(PROJECT_ID)
        : factoryKeys.connectionRules(PROJECT_ID, provider);
    if (provider === "slack") server.missingLinks = true;
    else server.ruleFailureAfter = null;
    await act(() => view.client.invalidateQueries({ queryKey: key }));
    expect(await within(connectionPage).findByRole("alert")).toHaveTextContent(
      "Couldn't load connection details. Please retry.",
    );
    expect(within(connectionPage).queryByText("No connections configured.")).toBeNull();
    if (provider === "slack") {
      server.missingLinks = false;
      const link = slackLink("unknown", "C0DEMO", "unknown");
      Object.assign(link, { manager_state: "future_state" });
      server.links = [link];
    } else {
      server.ruleFailureAfter = undefined;
      const rule = connectionRule(provider);
      rule.desired_state = "future_state";
      rule.health.state = "future_health";
      server.ruleRows = [rule];
    }
    fireEvent.click(within(connectionPage).getByRole("button", { name: "Retry" }));
    expect(await within(connectionPage).findByText("Unknown")).toBeVisible();
    expect(
      within(connectionPage).getByText("Connection details").closest("details"),
    ).not.toHaveAttribute("open");
    if (provider === "slack") server.linksNextCursor = "more";
    else {
      server.rulePageSize = 1;
      server.ruleRows.push(connectionRule(provider, true, "more"));
    }
    await act(() => view.client.invalidateQueries({ queryKey: key }));
    expect(await within(connectionPage).findByText("More connections may exist.")).toBeVisible();
    expect(within(connectionPage).getByRole("button", { name: "Show more" })).toBeVisible();
  },
);

it("hides unknown rule codes and uses the shared repair sentence for Slack", async () => {
  const server = serve({
    links: [{ ...slackLink("repair", "C0DEMO", "demo"), manager_state: "needs_repair" }],
  });
  const rule = connectionRule("jira");
  rule.desired_state = "future_state";
  Object.assign(rule.health, { state: "future_health", action: "future_action" });
  server.ruleRows = [rule];
  mount(<ConnectionsView />, undefined, CONNECTIONS_INFO);
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  const jira = await screen.findByRole("region", { name: "Jira" });
  fireEvent.click(await within(jira).findByRole("button", { name: "Open" }));
  const connectionPage = await screen.findByRole("dialog", { name: "Connections · Jira" });
  await within(connectionPage).findByText(rule.source_label);
  expect(within(connectionPage).getByText("Unknown")).toBeVisible();
  expect(within(connectionPage).queryByText(/future_/)).toBeNull();
  fireEvent.keyDown(connectionPage, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  fireEvent.click(
    await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
      name: "Open",
    }),
  );
  expect(await screen.findByText("Needs repair")).toBeVisible();
  expect(
    screen.getByText("Connect a host, then repair the watcher. Repair keeps it paused or active."),
  ).toBeVisible();
});
