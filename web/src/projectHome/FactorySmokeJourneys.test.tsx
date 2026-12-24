// Guards Factory flows, bounded sharing, rule reads and server run restrictions
// through real hooks and HTTP adapters.
import { useState, type ReactNode } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Toaster, toast } from "sonner";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CreateScheduledTaskDialog } from "@/components/scheduled/CreateScheduledTaskDialog";
import factorySlackManager from "@/components/scheduled/__fixtures__/factorySlackManager.json";
import { FACTORY_WATCHER_UNVERIFIED_MESSAGE } from "@/hooks/useFactoryWatcher";
import { projectsQueryOptions } from "@/hooks/useConversations";
import { SCHEDULED_TASKS_KEY, useScheduledTask } from "@/hooks/useScheduledTasks";
import { ProjectSettingsDialog } from "@/shell/ProjectSettingsDialog";
import type { ProjectSummary } from "@/hooks/useConversations";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { TaskDetailPage } from "@/pages/TaskDetailPage";
import { TasksPage } from "@/pages/TasksPage";
import { registeredPaletteCommands } from "@/test/paletteCommands";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, resolveServerInfo, type ServerInfo } from "@/lib/capabilities";
import {
  factoryKeys,
  type ConnectionRule,
  type ConnectionRuleProvider,
  type FactoryShare,
  type FactoryShareLevel,
  type FactoryStage,
  type ProjectConnections,
  type ProjectIdentity,
  type SlackLink,
  type Ticket,
  type TicketEdit,
  type TicketEvent,
  type TicketPullRequestRead,
  type TicketSignOffs,
} from "@/lib/factoryApi";
import { setOmnigentHostConfig } from "@/lib/host";
import { resolveIdentity } from "@/lib/identity";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import { writeAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import {
  decodeTriggerPrompt,
  triggerServiceName,
  TRIGGER_TEMPLATES,
  encodeTriggerPrompt,
  emptyTriggerFields,
  stripTriggerHeader,
  type TriggerSource,
} from "@/components/scheduled/triggerTemplates";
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

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const TICKET = `${PROJECT}/tickets/${TICKET_ID}`;
const LINKS = `${PROJECT}/slack/links`;
const CONNECTIONS = `${PROJECT}/factory/connections`;
const OWNER = "owner@example.test";
const PERSON = "reader@example.test";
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
    ruleRows: [] as ConnectionRule[],
    rulePageSize: 50,
    ruleListMissing: false,
    failLaterSlackPage: false,
    ruleFailure: null as
      | "not_found"
      | "unavailable"
      | "throttled"
      | "malformed"
      | "network"
      | "unclassified404"
      | "detail404"
      | null,
    ruleQueries: [] as URLSearchParams[],
    refuseProjects: false,
    linkPageSize: 50,
    linkQueries: [] as (string | null)[],
    linkPageGate: null as Promise<void> | null,
    taskCreates: [] as Record<string, unknown>[],
    taskEdits: [] as Record<string, unknown>[],
    refuseTasks: false,
    taskActionConflict: null as string | null,
    runConflict: "This watcher is being repaired; retry when repair finishes.",
    refuseLinks: false,
    missingLinks: false,
    connectionsError: null as "unsupported" | "resource" | null,
    refuseSettings: false,
    refuseProjectConfig: false,
    settingsFailure: null as 500 | "network" | null,
    claimedChannel: false,
    repairFails,
    ticket: newTicket(),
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
  };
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
    if (path === "/v1/info") return json({ ...INFO, ticket_activity_push: push });
    if (path === "/v1/scheduled-tasks" && method === "POST") {
      state.taskCreates.push(body);
      const row = { ...body, id: "created-task", state: "active", owner_user_id: OWNER };
      state.taskRows.push(row);
      return json(row);
    }
    if (
      path.startsWith("/v1/scheduled-tasks/") &&
      (method === "PATCH" || method === "DELETE") &&
      state.taskActionConflict
    )
      return json({ error: { code: "conflict", message: state.taskActionConflict } }, 409);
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
    if (path.startsWith("/v1/scheduled-tasks/") && path.endsWith("/run") && method === "POST")
      return json({ error: { code: "conflict", message: state.runConflict } }, 409);
    if (path.startsWith("/v1/scheduled-tasks/") && method === "GET") {
      if (path.endsWith("/runs")) return json({ runs: [] });
      const row = state.taskRows.find((task) => task.id === path.split("/").at(-1));
      return row ? json(row) : json({ detail: "Not found" }, 404);
    }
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
    if (path === "/v1/sessions/projects")
      return state.refuseProjects
        ? json({ detail: "Unavailable" }, 503)
        : json(state.ownedProjects);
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
    if (path === `${PROJECT}/connections/rules`) {
      state.ruleQueries.push(new URLSearchParams(requestUrl.search));
      if (state.ruleListMissing) return json({ error: { code: "not_found" } }, 404);
      const after = requestUrl.searchParams.get("after");
      if (after !== null && !after.startsWith("cursor:"))
        return json({ error: { code: "invalid_cursor" } }, 422);
      const rows = state.ruleRows
        .filter((rule) => rule.provider === requestUrl.searchParams.get("provider"))
        .sort((left, right) => left.id.localeCompare(right.id))
        .filter((rule) => after === null || rule.id.localeCompare(after.slice(7)) > 0);
      const pageRows = rows.slice(0, state.rulePageSize);
      return json(
        page(pageRows, rows.length > pageRows.length ? `cursor:${pageRows.at(-1)!.id}` : null),
      );
    }
    if (path.startsWith(`${PROJECT}/connections/rules/`)) {
      if (state.ruleFailure === "network") throw new TypeError("Connection interrupted");
      if (state.ruleFailure === "malformed") return new Response("not json", { status: 200 });
      if (state.ruleFailure === "unavailable") return json({ error: { code: "unavailable" } }, 503);
      if (state.ruleFailure === "unclassified404") return json({ detail: "not_found" }, 404);
      if (state.ruleFailure === "detail404") return json({ detail: { code: "not_found" } }, 404);
      if (state.ruleFailure === "throttled")
        return new Response(JSON.stringify({ error: { code: "rate_limited" } }), {
          status: 429,
          headers: { "Content-Type": "application/json", "Retry-After": "120" },
        });
      const id = decodeURIComponent(path.split("/").at(-1)!);
      const rule = state.ruleRows.find((row) => row.id === id);
      return state.ruleFailure === "not_found" || !rule
        ? json({ error: { code: "not_found", message: "Connection rule not found" } }, 404)
        : json(rule);
    }
    if (path === CONNECTIONS) {
      if (state.connectionsError === "unsupported") return json({ detail: "Not Found" }, 404);
      if (state.connectionsError === "resource")
        return json({ error: { code: "not_found", message: "Project not found" } }, 404);
      return json(state.connections);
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
    if (path === `${PROJECT}/tickets`) {
      state.ticketQueries.push(new URLSearchParams(requestUrl.search));
      return json(
        page(
          requestUrl.searchParams.get("stage_id") === state.ticket.stage_id ? [state.ticket] : [],
        ),
      );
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
      return json({ ticket: state.ticket, comment: entry });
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
    if (
      [
        `${TICKET}/sessions`,
        `${TICKET}/attachments`,
        `${PROJECT}/files`,
        `${PROJECT}/files/folders`,
      ].includes(path)
    )
      return json(page([]));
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
        };
        state.links.push(link);
        return json(link, 201);
      }
      const after = requestUrl.searchParams.get("after");
      state.linkQueries.push(after);
      if (after && state.failLaterSlackPage)
        return json({ error: { message: "Linked channels unavailable" } }, 503);
      if (after) await state.linkPageGate;
      const start = after ? Number(after) : 0;
      const end = start + state.linkPageSize;
      return json(
        page(state.links.slice(start, end), end < state.links.length ? String(end) : null),
      );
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
  info: ServerInfo | "loading" = INFO,
  queryOptions: { retry?: number; retryDelay?: number } = {},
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

function TicketView() {
  return (
    <FactoryTicketPanel
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      stages={STAGES}
      canEdit
      boardHref="/projects/Payments"
      expanded={false}
      onExpandedChange={() => undefined}
      onClose={() => undefined}
    />
  );
}

function BoardView() {
  const query = useProjectBoardSearchStore((state) => state.query);
  const location = useLocation();
  return (
    <SidebarDataProvider>
      <header aria-label="Project header" className="flex items-center justify-between">
        <ProjectHomeTitle projectName="Payments" />
        <ProjectHomeHeaderActions projectName="Payments" />
      </header>
      <FactoryProjectGate
        projectName="Payments"
        searchQuery={query}
        sessionsBoard={<p>Sessions</p>}
      />
      <output aria-label="Current route">{location.search}</output>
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
function ConnectionsView({ owner = true }: { owner?: boolean } = {}) {
  return (
    <FactoryConnectionsMenu
      projectId={PROJECT_ID}
      projectName="Payments"
      initialStage={STAGES[0]}
      owner={owner}
      slackAvailable
    />
  );
}

async function openSlackConnections() {
  fireEvent.click(await screen.findByRole("button", { name: "Connections" }));
  fireEvent.click(await screen.findByRole("button", { name: "Manage channel links" }));
  return screen.findByRole("region", { name: /Slack channels/ });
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

// Permission and visibility boundaries must not become a background task inventory.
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
  const sharedCapabilitiesOff = mode.startsWith("shared-capabilities-off");
  if (mode.startsWith("shared")) {
    server.connections = {
      object: "project.connections",
      configured_count: 2,
      configured_count_more: false,
      source_scan_complete: true,
      sources: [{ provider: "jira", automation_count: 1, states: ["active"] }],
      slack_count: 1,
      slack_count_more: false,
    };
    server.links = [
      {
        id: "channel-link",
        channel_id: "C0123ABCD",
        channel_name: "project-updates",
        team_id: "T0123ABCD",
        linked_by: OWNER,
        linked_at: 1,
        manager_task_id: "private-watcher-task",
        desired_state: "active",
        manager_state: "active",
      },
    ];
  }
  server.refuseTasks = mode === "unavailable";
  server.missingLinks = mode === "shared-details-unavailable";
  if (mode === "shared-unsupported") server.connectionsError = "unsupported";
  if (mode === "shared-resource-missing") server.connectionsError = "resource";
  if (mode === "no-stages") {
    server.taskRows = [{ ...sourceAutomation(), id: "existing-intake", name: "Existing intake" }];
  }
  const info = {
    ...CONNECTIONS_INFO,
    features: {
      ...CONNECTIONS_INFO.features,
      factory: !["factory-off", "shared-factory-off"].includes(mode),
      session_orchestration: !mode.endsWith("orchestration-off") && !sharedCapabilitiesOff,
    },
    automations_enabled: !mode.endsWith("automations-off") && !sharedCapabilitiesOff,
    scheduled_task_projects: !mode.endsWith("projects-off") && !sharedCapabilitiesOff,
    scheduled_task_session_modes: !mode.endsWith("modes-off") && !sharedCapabilitiesOff,
  };
  const view = mount(
    <FactoryConnectionsMenu
      projectId={PROJECT_ID}
      projectName="Payments"
      initialStage={mode === "no-stages" ? undefined : STAGES[0]}
      owner={!mode.startsWith("shared")}
      slackAvailable={
        (mode.endsWith("off") || mode.startsWith("shared")) &&
        mode !== "shared-capabilities-off-no-slack"
      }
    />,
    undefined,
    info,
  );
  const taskReads = () => server.requests.filter((request) => request.includes("scheduled-tasks"));
  const connectionReads = () =>
    server.requests.filter((request) => request === `GET ${CONNECTIONS}`);
  expect(taskReads()).toEqual([]);
  expect(connectionReads()).toEqual([]);
  if (mode === "factory-off") {
    expect(screen.queryByRole("button", { name: "Connections" })).toBeNull();
    expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
    return;
  }
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  if (mode === "shared-unsupported") {
    expect(
      await screen.findByText(/Connection details aren’t available from this server yet/),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    return;
  }
  if (mode === "shared-resource-missing") {
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t load project connections.",
    );
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
    return;
  }
  if (mode.startsWith("shared")) {
    expect(await screen.findByText("1 configured · active")).toBeVisible();
    expect(screen.getByRole("button", { name: "Connections" })).toBeVisible();
    expect(screen.getByText("1 linked")).toBeVisible();
    expect(screen.getByText(/read-only for your project role/)).toBeVisible();
    expect(screen.queryByText("Your automations", { exact: false })).toBeNull();
    expect(taskReads()).toEqual([]);
    expect(screen.queryByRole("button", { name: "Manage channel links" })).toBeNull();
    expect(connectionReads()).toHaveLength(1);
    if (mode === "shared") {
      server.connections.source_scan_complete = false;
      server.connections.configured_count_more = true;
      await act(() =>
        view.client.invalidateQueries({ queryKey: factoryKeys.connections(PROJECT_ID) }),
      );
      expect(await screen.findByText("1+ configured · active")).toBeVisible();
      expect(screen.getAllByText("Unknown")).toHaveLength(3);
      expect(screen.queryByText("Not configured")).toBeNull();
      expect(connectionReads()).toHaveLength(2);
    }
    if (mode === "shared-capabilities-off-no-slack") {
      expect(screen.getByRole("button", { name: "View" })).toBeDisabled();
      expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
      return;
    }
    fireEvent.click(screen.getByRole("button", { name: "View" }));
    const details = await screen.findByRole("dialog", { name: "Connections · Slack channels" });
    if (mode === "shared-details-unavailable") {
      expect(await within(details).findByRole("alert")).toHaveTextContent("Project not found");
      server.missingLinks = false;
      fireEvent.click(within(details).getByRole("button", { name: "Try again" }));
    }
    expect(await within(details).findByText("#project-updates")).toBeVisible();
    expect(within(details).getByText(/answered by its Lead/)).toBeVisible();
    expect(within(details).getByText("Active")).toBeVisible();
    expect(within(details).queryByRole("button", { name: /Pause|Unlink|Repair/ })).toBeNull();
    expect(within(details).queryByRole("button", { name: "Link channel" })).toBeNull();
    expect(within(details).queryByRole("link", { name: "Open watcher" })).toBeNull();
    expect(screen.queryByText("private-watcher-task")).toBeNull();
    return;
  }
  if (mode.endsWith("off")) {
    fireEvent.click(screen.getByRole("button", { name: "Manage channel links" }));
    await screen.findByRole("region", { name: /Slack channels/ });
    await screen.findByText("No Slack channels linked.");
    expect(taskReads()).toEqual([]);
    expect(screen.queryByText("Your automations", { exact: false })).toBeNull();
    return;
  }
  if (mode === "unavailable") {
    await screen.findByText("Could not load your automations.");
    expect(screen.queryByText("No automations configured.")).toBeNull();
    expect(screen.queryByText("PRIVATE provider detail")).toBeNull();
    return;
  }
  await screen.findAllByText("No automations configured.");
  expect(taskReads()).toHaveLength(1);
  if (mode === "no-stages") {
    expect(await screen.findByText("Existing intake")).toBeVisible();
    expect(
      within(screen.getByRole("region", { name: "Jira" })).getByRole("link", {
        name: "View settings and runs",
      }),
    ).toHaveAttribute("href", "/tasks/existing-intake");
    const reason = "Add a project stage before setting up intake.";
    expect(screen.getByText(reason)).toBeVisible();
    for (const button of screen.getAllByRole("button", { name: "Set up automation" })) {
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(reason);
    }
  }
  expect(screen.getByRole("button", { name: "Manage channel links" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  await act(() => view.client.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY }));
  expect(taskReads()).toHaveLength(1);
});

function sourceAutomation(linkBack = false, source: TriggerSource = "jira") {
  const prompt = encodeTriggerPrompt(
    {
      source,
      ...emptyTriggerFields(source),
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

// A successful task/run is not proof of provider access or confirmed ticket intake.
it("shows task states and last runs and hides other owners' and projects' tasks", async () => {
  const base = sourceAutomation();
  await mountBoardConnections([
    { ...base, id: "never", name: "New source" },
    { ...base, id: "paused", name: "Paused source", state: "paused" },
    { ...base, id: "unknown", name: "Unknown source", state: "", last_run_status: "" },
    {
      ...base,
      id: "completed",
      name: "Finite source",
      state: "completed",
      last_run_status: "succeeded",
      last_run_at: 1_700_000_000,
    },
    ...["failed", "running", "scheduled", "incomplete"].map((status) => ({
      ...base,
      id: status,
      name: `${status} source`,
      last_run_status: status,
      last_run_at: status === "scheduled" ? null : 1_700_000_000,
      error_detail: "PRIVATE provider detail",
    })),
    { ...base, id: "shared", name: "Someone else's source", viewer_role: "viewer" },
    { ...base, id: "elsewhere", name: "Another project", project_id: "other" },
  ]);
  await screen.findByText("New source");
  for (const [name, state, lastRun] of [
    ["New source", "Active", "Never run"],
    ["Paused source", "Paused", "Never run"],
    ["Finite source", "Completed", "Succeeded"],
    ["Unknown source", "Unavailable", "Unavailable"],
    ["failed source", "Active", "Failed"],
    ["running source", "Active", "Running"],
    ["scheduled source", "Active", "Scheduled"],
    ["incomplete source", "Active", "Incomplete"],
  ]) {
    const row = within(screen.getByText(name).parentElement!);
    expect(row.getByText(`State: ${state}`)).toBeVisible();
    expect(row.getByText(`Last run: ${lastRun}`)).toBeVisible();
  }
  expect(screen.queryByText("Someone else's source")).toBeNull();
  expect(screen.queryByText("Another project")).toBeNull();
  expect(screen.queryByText("PRIVATE provider detail")).toBeNull();
  expect(screen.getAllByText("Scope: PAY")[0]).toBeVisible();
  expect(screen.getAllByRole("link", { name: "View settings and runs" })[0]).toHaveAttribute(
    "href",
    "/tasks/never",
  );
});

it("keeps stale rows through a refresh outage and opens Jira setup without saving", async () => {
  const base = sourceAutomation();
  const { server, view } = await mountBoardConnections([
    { ...base, id: "never", name: "New source" },
    {
      ...base,
      id: "failed",
      name: "failed source",
      last_run_status: "failed",
      last_run_at: 1_700_000_000,
      error_detail: "PRIVATE provider detail",
    },
  ]);
  await screen.findByText("New source");
  server.refuseTasks = true;
  await act(() => view.client.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY }));
  await screen.findByText(/Could not refresh/);
  expect(screen.getByText("New source")).toBeVisible();
  expect(screen.queryByText("PRIVATE provider detail")).toBeNull();
  server.refuseTasks = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByText(/Could not refresh/)).toBeNull());
  expect(screen.getByText("Verified account access: Not available yet")).toBeVisible();
  expect(screen.getByText("Confirmed ticket intake: Not available yet")).toBeVisible();
  fireEvent.click(
    within(screen.getByRole("region", { name: "Jira" })).getByRole("button", {
      name: "Set up automation",
    }),
  );
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: /Advanced settings/ }));
  expect(await within(dialog).findByTestId("task-project-trigger")).toHaveTextContent("Payments");
  expect(server.requests.some((request) => request.startsWith("POST"))).toBe(false);
  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Connections" })).toHaveFocus());
});

it("hands the Connections menu off to Slack channel links and keeps settings free of them", async () => {
  const { view } = await mountBoardConnections([
    { ...sourceAutomation(), id: "never", name: "New source" },
  ]);
  // Follow the board entry so a callback alone cannot satisfy this journey.
  fireEvent.click(await screen.findByRole("button", { name: "Manage channel links" }));
  const connections = await screen.findByRole("dialog", { name: "Connections · Slack channels" });
  expect(await within(connections).findByText("Slack channels")).toBeVisible();
  expect(screen.queryByRole("dialog", { name: "Project settings" })).toBeNull();
  await waitFor(() =>
    expect(screen.queryByRole("heading", { name: "Connections", hidden: true })).toBeNull(),
  );
  fireEvent.keyDown(connections, { key: "Escape" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Connections" })).toHaveFocus());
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

it("caps automatic legacy seeking while keeping manual paging available", async () => {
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
  await screen.findByText(
    "This activity item hasn’t loaded yet. Use Load earlier activity to continue.",
  );
  expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(30);
  expect(server.eventQueries).toHaveLength(31);
  const more = screen.getByRole("button", { name: "Load earlier activity" });
  expect(more).toBeVisible();
  fireEvent.click(more);
  await waitFor(() => expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(31));
  expect(server.eventQueries).toHaveLength(32);
});

it("loads older entries on a forward-only server without reverse paging", async () => {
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
  const slack = await openSlackConnections();
  await within(slack).findByText("No Slack channels linked.");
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
  fireEvent.click(within(slack).getByRole("button", { name: "Unlink #project-updates" }));
  await within(slack).findByText("No Slack channels linked.");
  expect(server.links).toEqual([]);
  expect(server.requests.some((request) => request.endsWith("/repair"))).toBe(false);
  fireEvent.change(channel(), {
    target: { value: "https://app.slack.com/client/T0123ABCD/C0123ABCD" },
  });
  fireEvent.click(within(slack).getByRole("button", { name: "Link channel" }));
  expect(await within(slack).findByText("C0123ABCD")).toBeVisible();
  expect(server.links[0]).toMatchObject({ channel_id: "C0123ABCD", team_id: "T0123ABCD" });
  expect(within(slack).queryByRole("button", { name: "Link channel" })).toBeNull();
  fireEvent.click(within(slack).getByRole("button", { name: "Unlink C0123ABCD" }));
  await within(slack).findByText("No Slack channels linked.");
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
    "Couldn’t refresh linked channels",
  );
  expect(within(slack).getByText("G0987MNOP")).toBeVisible();
  server.refuseLinks = false;
  fireEvent.click(within(slack).getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(within(slack).queryByRole("alert")).toBeNull());
  fireEvent.click(within(slack).getByRole("button", { name: "Unlink G0987MNOP" }));
  await within(slack).findByText("No Slack channels linked.");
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
    fireEvent.click(screen.getByRole("button", { name: "Manage channel links" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Loading Slack channel settings");
    expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
    server.refuseSettings = true;
    await act(async () => releaseSettings());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t load Slack channel settings.",
    );
    expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);
    server.refuseSettings = false;
    server.settingsGate = null;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("No Slack channels linked.")).toBeVisible();
    return;
  }
  const { client } = mount(<SettingsView />, undefined, CONNECTIONS_INFO);
  const toggle = await screen.findByRole("switch", { name: "Factory" });
  await waitFor(() => expect(toggle).toBeEnabled());
  fireEvent.click(await screen.findByRole("button", { name: "Connections" }));
  fireEvent.click(await screen.findByRole("button", { name: "Manage channel links" }));
  expect(await screen.findByRole("dialog", { name: "Connections · Slack channels" })).toBeVisible();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(toggle).toHaveAttribute("aria-checked", String(gates.enabled));
  expect(screen.queryByRole("region", { name: /Slack channels/ })).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("Slack channel management is unavailable");
  expect(server.requests.filter((request) => request.includes("/slack/"))).toEqual([]);

  if (!gates.betaAvailable) return;
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).toBeChecked());
  await openSlackConnections();
  await screen.findByText("No Slack channels linked.");
  expect(toggle).toBeChecked();
  // Another browser can opt the project out while Connections remains open.
  server.enabled = false;
  await act(() => client.invalidateQueries({ queryKey: factoryKeys.optIn(PROJECT_ID) }));
  await waitFor(() => expect(toggle).not.toBeChecked());
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByRole("region", { name: /Slack channels/ })).toBeNull();
  expect(server.enabled).toBe(false);
});

// Current and retiring watchers stay read-only; unbound automations retain their editor.
it.each([
  ...[
    "generated",
    "pending",
    "unavailable",
    "factory-off",
    "opted-out",
    "foreign",
    "missing",
    "unbound",
  ].map((mode) => ({ mode, automationsV2: true })),
  { mode: "generated", automationsV2: false },
  { mode: "pending", automationsV2: false },
  { mode: "opted-out", automationsV2: false },
  { mode: "missing", automationsV2: false },
])(
  "opens stored watcher ownership safely: $mode, automations_v2=$automationsV2",
  async ({ mode, automationsV2 }) => {
    const server = serve();
    const factoryFetch = globalThis.fetch;
    const task = {
      ...factorySlackManager,
      id: "factory-manager",
      owner_user_id: OWNER,
      created_at: 1,
      updated_at: 2,
      name: "Slack manager",
      agent_id: "manager-agent",
      timezone: "UTC",
      session_id: "manager-session",
      execution_target: "connected_host",
      session_mode: mode === "pending" ? "new" : "continue",
      state: "active",
      workspace: null,
      host_id: null,
      model_override: null,
      reasoning_effort: null,
      permission_mode: null,
    };
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/v1/scheduled-tasks/factory-manager") return Promise.resolve(json(task));
      if (path === "/v1/scheduled-tasks/factory-manager/runs")
        return Promise.resolve(json({ runs: [] }));
      if (path === `/v1/projects/${"1".repeat(32)}/slack/links`) {
        server.requests.push(`GET ${path}`);
        // The server hides links of another owner's or an opted-out project.
        return Promise.resolve(
          mode === "foreign" || mode === "opted-out"
            ? json({ error: { code: "not_found", message: "Project not found" } }, 404)
            : mode === "unavailable"
              ? json({ error: { code: "unavailable", message: "Binding unavailable" } }, 503)
              : mode === "missing"
                ? json(page([]))
                : json(
                    page([
                      {
                        ...slackLink("2".repeat(32), "C0FACTORY", "demo"),
                        manager_task_id:
                          mode === "pending" || mode === "unbound" ? "replacement-task" : task.id,
                        created_manager_task_id:
                          mode === "pending" || mode === "unbound" ? "replacement-task" : task.id,
                        ...(mode === "pending" ? { retiring_manager_task_id: task.id } : {}),
                        desired_state: "active",
                      },
                    ]),
                  ),
        );
      }
      return factoryFetch(input, init);
    });
    function WatcherEditor() {
      const { data: loadedTask } = useScheduledTask("factory-manager");
      return (
        loadedTask && (
          <CreateScheduledTaskDialog open onOpenChange={() => undefined} editingTask={loadedTask} />
        )
      );
    }
    const view = mount(
      <SidebarDataProvider>
        <WatcherEditor />
      </SidebarDataProvider>,
      undefined,
      {
        ...CONNECTIONS_INFO,
        features: { ...CONNECTIONS_INFO.features, factory: mode !== "factory-off" },
      },
    );
    if (mode !== "factory-off" && mode !== "missing" && mode !== "unbound") {
      await screen.findByRole("heading", { name: "Slack watcher" });
      await waitFor(() => expect(view.client.isFetching()).toBe(0));
      expect(screen.queryByTestId("task-name-input")).toBeNull();
      expect(screen.queryByTestId("create-scheduled-task-submit")).toBeNull();
    } else {
      expect(await screen.findByTestId("task-name-input")).toHaveValue("Slack manager");
    }
    if (mode === "factory-off")
      expect(
        server.requests.filter((request) => request.includes(`/projects/${"1".repeat(32)}/`)),
      ).toEqual([]);
    view.unmount();
    server.taskRows = [task];
    const list = mount(
      <SidebarDataProvider>
        <Routes>
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/tasks/:taskId" element={<TaskDetailPage watcherOnly={!automationsV2} />} />
        </Routes>
      </SidebarDataProvider>,
      "/tasks",
      {
        ...CONNECTIONS_INFO,
        features: {
          ...CONNECTIONS_INFO.features,
          factory: mode !== "factory-off",
          automations_v2: automationsV2,
          quick_pick_palette: true,
        },
      },
    );
    await screen.findByTestId("scheduled-task-row");
    await waitFor(() => expect(list.client.isFetching()).toBe(0));
    if (
      mode === "generated" ||
      mode === "pending" ||
      mode === "opted-out" ||
      mode === "unavailable" ||
      mode === "foreign"
    ) {
      fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
      for (const control of ["task-edit", "task-delete", "task-pause-toggle"]) {
        const item = screen.getByTestId(control);
        expect(item).toHaveAttribute("aria-disabled", "true");
        if (mode === "generated") fireEvent.click(item);
      }
      expect(screen.queryByTestId("task-name-input")).toBeNull();
      if (mode === "pending") {
        expect(screen.getByTestId("task-run-now")).toHaveAttribute("aria-disabled", "true");
        fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
        await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
        const edit = registeredPaletteCommands().find(
          (command) => command.label === "Edit “Slack manager”…",
        );
        expect(edit).toBeDefined();
        act(() => edit!.run());
      } else {
        fireEvent.click(screen.getByRole("menuitem", { name: "Open watcher" }));
      }
      await screen.findByTestId("task-detail-page");
      expect(screen.getByTestId("task-detail-edit")).toBeDisabled();
      expect(screen.getByTestId("task-detail-delete")).toBeDisabled();
      expect(screen.getByTestId("task-detail-pause-toggle")).toBeDisabled();
      if (mode === "pending") expect(screen.getByTestId("task-detail-run-now")).toBeDisabled();
      await screen.findByText("No runs yet.");
    } else {
      const edit = registeredPaletteCommands().find(
        (command) => command.label === "Edit “Slack manager”…",
      );
      expect(edit).toBeDefined();
      act(() => edit!.run());
      expect(await screen.findByTestId("task-name-input")).toHaveValue("Slack manager");
      expect(screen.queryByTestId("task-detail-page")).toBeNull();
    }
    usePaletteCommandsStore.setState({ groups: {} });
    expect(server.requests.some((request) => /^(PATCH|DELETE|POST) /.test(request))).toBe(false);
  },
);

function slackLink(id: string, channelId: string, name: string | null): SlackLink {
  return {
    id,
    channel_id: channelId,
    team_id: "T0WORK",
    channel_name: name,
    linked_by: "owner@example.com",
    linked_at: 1,
  };
}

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

it.each(
  WATCHER_PROVIDERS.flatMap((provider) =>
    (["list", "menu", "detail"] as const).flatMap((surface) =>
      (["active", "paused"] as const).map((state) => ({
        provider,
        surface,
        state,
        kind: "unverified",
      })),
    ),
  ).concat([{ provider: "jira", surface: "detail", state: "active", kind: "something_new" }]),
)(
  "locks $kind ownership with a $provider prompt on $surface when $state",
  async ({ provider, surface, state, kind }) => {
    const server = serve();
    const user = userEvent.setup();
    server.taskRows = [
      {
        ...managedWatcherRow(provider),
        prompt:
          provider === "slack"
            ? factorySlackManager.prompt
            : sourceAutomation(false, provider).prompt,
        state,
        managed_by: { kind },
      },
    ];
    const detail = surface === "detail";
    const view = mount(
      <SidebarDataProvider>
        <Routes>
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </SidebarDataProvider>,
      detail ? "/tasks/managed-watcher" : "/tasks",
      { ...CONNECTIONS_INFO, scheduled_task_clone: true },
    );
    await screen.findByTestId(detail ? "task-detail-page" : "scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(screen.getAllByText(FACTORY_WATCHER_UNVERIFIED_MESSAGE)[0]).toBeVisible();
    expect(screen.queryByRole("link", { name: "Manage in Connections" })).toBeNull();
    if (!detail) fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    await inOrder(
      ["edit", "delete", "pause-toggle", "run-now", "share", "clone"],
      async (action) => {
        const control = screen.getByTestId(`${detail ? "task-detail" : "task"}-${action}`);
        if (detail) expect(control).toBeDisabled();
        else expect(control).toHaveAttribute("aria-disabled", "true");
        const target = detail ? control.parentElement! : control;
        await user.click(target);
        target.focus();
        await user.keyboard("{Enter} ");
      },
    );
    expect(screen.getAllByText(FACTORY_WATCHER_UNVERIFIED_MESSAGE)[0]).toBeVisible();
    expect(screen.queryByRole("link", { name: "Manage in Connections" })).toBeNull();
    expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
  },
);

// Authoritative ownership must lock every entry point without a binding lookup.
it.each(
  WATCHER_PROVIDERS.flatMap((provider) =>
    (["current", "retiring", "paused", "completed", "viewer", "factory-off"] as const).map(
      (mode) => ({ provider, mode }),
    ),
  ),
)(
  "keeps $provider $mode watcher actions read-only in the list and direct detail",
  async ({ provider, mode }) => {
    const server = serve();
    const user = userEvent.setup();
    const row = {
      ...sourceAutomation(),
      prompt: factorySlackManager.prompt,
      id: "managed-watcher",
      name: "Managed watcher",
      timezone: "UTC",
      created_at: 1,
      updated_at: 2,
      state: mode === "paused" || mode === "completed" ? mode : "active",
      viewer_role: mode === "viewer" ? "viewer" : "owner",
      managed_by: {
        kind: provider === "slack" ? "slack_binding" : "connection_rule",
        project_id: PROJECT_ID,
        connection_id: "connection-1",
        provider,
        watcher: mode === "retiring" ? "retiring" : "current",
        slack_channel_id: provider === "slack" ? "C0EXAMPLE" : null,
        run_blocked_reason:
          mode === "current" || mode === "viewer" || mode === "factory-off"
            ? null
            : `Watcher is ${mode}.`,
      },
    };
    server.taskRows = [row];
    const info = {
      ...CONNECTIONS_INFO,
      features: { ...CONNECTIONS_INFO.features, factory: mode !== "factory-off" },
      scheduled_task_clone: true,
    };
    const view = mount(
      <SidebarDataProvider>
        <Routes>
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </SidebarDataProvider>,
      "/tasks",
      info,
    );
    await view.client.fetchQuery(projectsQueryOptions());
    await screen.findByTestId("scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    const menu = screen.getByRole("menu");
    const names = {
      slack: "Slack",
      jira: "Jira",
      linear: "Linear",
      github: "GitHub",
      pagerduty: "PagerDuty",
    };
    expect(
      within(menu).getByText(
        new RegExp(`project's ${names[provider]} connection in Factory Connections`),
      ),
    ).toBeVisible();
    expect(within(menu).getByRole("link", { name: "Manage in Connections" })).toHaveAttribute(
      "href",
      `/projects/Payments?projectId=${PROJECT_ID}&connections=${provider}&connection=connection-1`,
    );
    if (mode === "viewer") {
      expect(within(menu).getByText(/Ask the project owner to manage it/)).toBeVisible();
      expect(within(menu).queryByText(/Go there to pause/)).toBeNull();
    }
    if (mode === "current") {
      screen.getByTestId("task-edit").focus();
      await user.keyboard("{Tab}");
      expect(
        within(screen.getByRole("dialog", { name: "Automation connection" })).getByRole("link", {
          name: "Manage in Connections",
        }),
      ).toHaveFocus();
    }
    await inOrder(
      ["task-edit", "task-delete", "task-pause-toggle", "task-clone", "task-share"],
      async (id) => {
        const item = screen.getByTestId(id);
        expect(item).toHaveAttribute("aria-disabled", "true");
        await user.click(item);
        item.focus();
        await user.keyboard("{Enter} ");
      },
    );
    const canRun = mode === "current" || mode === "factory-off";
    if (canRun) {
      expect(screen.getByTestId("task-run-now")).not.toHaveAttribute("aria-disabled");
    } else {
      expect(screen.getByTestId("task-run-now")).toHaveAttribute("aria-disabled", "true");
      await user.click(screen.getByTestId("task-run-now"));
      screen.getByTestId("task-run-now").focus();
      await user.keyboard("{Enter} ");
    }
    view.unmount();
    mount(
      <SidebarDataProvider>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </SidebarDataProvider>,
      "/tasks/managed-watcher",
      info,
    );
    await screen.findByTestId("task-detail-page");
    await screen.findByText("No runs yet.");
    if (mode === "current") {
      const edit = screen.getByRole("group", { name: "Edit automation" });
      edit.focus();
      await user.keyboard("{Enter}{Tab}");
      const explanation = await screen.findByRole("dialog");
      expect(
        within(explanation).getByRole("link", { name: "Manage in Connections" }),
      ).toHaveFocus();
      await user.keyboard("{Escape}");
    }
    await inOrder(
      [
        "task-detail-edit",
        "task-detail-delete",
        "task-detail-pause-toggle",
        "task-detail-share",
        "task-detail-clone",
      ],
      async (id) => {
        const button = screen.getByTestId(id);
        expect(button).toBeDisabled();
        await user.click(button.parentElement!);
        button.parentElement!.focus();
        await user.keyboard("{Enter} ");
      },
    );
    if (canRun) expect(screen.getByTestId("task-detail-run-now")).toBeEnabled();
    else expect(screen.getByTestId("task-detail-run-now")).toBeDisabled();
    const guidance = within(screen.getByTestId("task-detail-page"))
      .getByText(/managed by the project's/)
      .closest("p")!;
    expect(guidance).not.toHaveAttribute("role", "status");
    expect(within(guidance).getByRole("link", { name: "Manage in Connections" })).toBeVisible();
    expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
    expect(server.requests.filter((request) => request.includes("/slack/links"))).toEqual([]);
  },
);

function ConnectionRoute() {
  const location = useLocation();
  return (
    <>
      <output aria-label="Connection route">{location.search}</output>
      <output aria-label="Connection path">{location.pathname}</output>
    </>
  );
}

function managedWatcherRow(provider: (typeof WATCHER_PROVIDERS)[number]) {
  return {
    ...sourceAutomation(),
    ...factorySlackManager,
    id: "managed-watcher",
    name: `Target ${provider} rule`,
    timezone: "UTC",
    created_at: 1,
    updated_at: 2,
    state: "active",
    viewer_role: "owner",
    managed_by: {
      kind: provider === "slack" ? "slack_binding" : "connection_rule",
      project_id: PROJECT_ID,
      connection_id: "connection-1",
      provider,
      watcher: "current",
      slack_channel_id: provider === "slack" ? "C0TARGET" : null,
      run_blocked_reason: null,
    },
  };
}

function staleSlackWatcher() {
  const row = managedWatcherRow("slack");
  return {
    row: {
      ...row,
      prompt: row.prompt
        .replaceAll("1".repeat(32), PROJECT_ID)
        .replaceAll("2".repeat(32), "a".repeat(32)),
      managed_by: null,
    },
    link: {
      ...slackLink("a".repeat(32), "C0FACTORY", "stale"),
      manager_task_id: "other-watcher",
    },
  };
}

function connectionRule(
  provider: ConnectionRuleProvider,
  manager = false,
  id = "connection-1",
): ConnectionRule {
  const reader = {
    object: "project.connection_rule" as const,
    id,
    project_id: PROJECT_ID,
    provider,
    source_label: id === "connection-1" ? `Target ${provider} rule` : "Other rule",
    desired_state: "active",
    health: { state: "needs_repair" },
    events: ["created"],
    destination: { kind: "factory_ticket" },
    can_manage: false as const,
  };
  return manager
    ? {
        ...reader,
        can_manage: true,
        provider_instance: "https://example.test",
        source_scope: {},
        filters: {},
        destination: { kind: "factory_ticket", stage_id: "open" },
        destination_project_id: PROJECT_ID,
        revision: 1,
        health: {
          state: "needs_repair",
          reason: "The watcher is missing.",
          action: "Repair this connection.",
        },
        account_user_id: OWNER,
      }
    : reader;
}

// The provider alone cannot identify the managing rule when it has multiple connections.
it.each([
  ...WATCHER_PROVIDERS.map((provider) => ({ provider, owner: true })),
  ...WATCHER_PROVIDERS.map((provider) => ({ provider, owner: false })),
])("selects the exact $provider connection, owner=$owner", async ({ provider, owner }) => {
  const server = serve({
    links: [
      slackLink("other-connection", "C0OTHER", "other"),
      slackLink("connection-1", "C0TARGET", "slack-target"),
    ],
  });
  server.permissionLevel = owner ? LEVEL_MANAGE : LEVEL_READ;
  if (provider !== "slack")
    server.ruleRows = [
      connectionRule(provider, owner, "other-connection"),
      connectionRule(provider, owner),
    ];
  const target = {
    ...managedWatcherRow(provider),
    prompt:
      provider === "slack" ? factorySlackManager.prompt : sourceAutomation(false, provider).prompt,
  };
  server.taskRows = [
    {
      ...target,
      id: "other-watcher",
      name: "Other rule",
      managed_by: { ...target.managed_by, connection_id: "other-connection" },
    },
    target,
  ];
  const view = mount(
    <SidebarDataProvider>
      <>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
          <Route path="/projects/:name" element={<ConnectionsView owner={owner} />} />
        </Routes>
        <ConnectionRoute />
      </>
    </SidebarDataProvider>,
    "/tasks/managed-watcher",
    CONNECTIONS_INFO,
  );
  const link = await screen.findByRole("link", { name: "Manage in Connections" });
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  await userEvent.setup().click(link);
  const name = provider === "slack" ? "#slack-target" : `Target ${provider} rule`;
  const selected = await screen.findByText(name);
  expect(selected.closest('[aria-current="true"]')).toHaveClass("ring-2");
  const other = screen.getByText(provider === "slack" ? "#other" : "Other rule");
  expect(other.closest('[aria-current="true"]')).toBeNull();
  if (provider !== "slack") {
    const current = selected.closest("li")!;
    expect(within(current).queryByRole("button")).toBeNull();
    if (owner) {
      expect(within(current).getByText(`Connected by: ${OWNER}`)).toBeVisible();
      expect(within(current).getByText("The watcher is missing.")).toBeVisible();
      expect(within(current).getByText("Repair this connection.")).toBeVisible();
    } else {
      expect(screen.queryByText("The watcher is missing.")).toBeNull();
      expect(screen.queryByRole("button", { name: /Pause|Repair|Disconnect|Set up/ })).toBeNull();
    }
    expect(
      server.requests.filter((request) => request.endsWith("/rules/connection-1")),
    ).toHaveLength(1);
    expect(
      server.requests.filter((request) => request.endsWith("/connections/rules")),
    ).toHaveLength(1);
    expect(
      server.requests.filter((request) => request.endsWith("/rules/other-connection")),
    ).toHaveLength(0);
  }
  await waitFor(() =>
    expect(screen.getByLabelText("Connection route")).toHaveTextContent(`?projectId=${PROJECT_ID}`),
  );
});

// Owner, reader and project opt-in gates must block deep-linked rule reads.
it.each(
  (["jira", "linear", "github", "pagerduty"] as const).flatMap((provider) =>
    (["owner", "reader", "opted-out"] as const).map((gate) => ({ provider, gate })),
  ),
)("keeps the $provider rule view hidden for $gate", async ({ provider, gate }) => {
  const server = serve({ enabled: gate !== "opted-out" });
  if (gate === "opted-out") server.connectionsError = "resource";
  const view = mount(
    gate === "opted-out" ? <BoardView /> : <ConnectionsView owner={gate === "owner"} />,
    `/projects/Payments?connections=${provider}&connection=connection-1`,
    {
      ...CONNECTIONS_INFO,
      factory_available: gate !== "reader",
      features: { ...CONNECTIONS_INFO.features, factory: gate !== "owner" },
    },
  );
  if (gate === "opted-out") {
    await waitFor(() => expect(server.requests).toContain(`GET ${PROJECT}/factory`));
    expect(await screen.findByText("Sessions")).toBeVisible();
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
  } else {
    await act(async () => undefined);
  }
  expect(screen.queryByRole("button", { name: "Connections" })).toBeNull();
  expect(screen.queryByRole("button", { name: "View connections" })).toBeNull();
  expect(screen.queryByText(/Loading connection/)).toBeNull();
  expect(server.requests.filter((request) => request.includes("/connections/rules"))).toHaveLength(
    0,
  );
});

it.each(WATCHER_PROVIDERS)(
  "reports a missing %s connection after resolving it",
  async (provider) => {
    serve({ links: [] });
    mount(
      <>
        <ConnectionsView />
        <ConnectionRoute />
      </>,
      `/projects/Payments?connections=${provider}&connection=missing`,
      CONNECTIONS_INFO,
    );
    expect(
      await screen.findByText(
        provider === "slack"
          ? "This connection no longer exists or isn't available in this view."
          : "This connection no longer exists.",
      ),
    ).toBeVisible();
    expect(screen.queryByRole("dialog", { name: "Connections · Slack channels" })).toBeNull();
    await waitFor(() => expect(screen.getByLabelText("Connection route").textContent).toBe(""));
  },
);

// Project rows must retain the same locks even without list-page action callbacks.
it.each(WATCHER_PROVIDERS)("locks the %s watcher in project automations", async (provider) => {
  const server = serve();
  server.taskRows = [
    {
      ...managedWatcherRow(provider),
      id: "project-watcher",
      name: "Project watcher",
    },
  ];
  mount(
    <FactoryProjectAutomations
      projectId={PROJECT_ID}
      projectName="Payments"
      owner
      focusOnOpen={false}
      onClose={() => undefined}
    />,
    undefined,
    CONNECTIONS_INFO,
  );
  const row = await screen.findByTestId("factory-automation-row");
  expect(within(row).getByRole("link", { name: "Manage in Connections" })).toBeVisible();
  fireEvent.pointerDown(within(row).getByTestId("task-row-menu"), { button: 0 });
  for (const id of ["task-edit", "task-pause-toggle", "task-delete", "task-share", "task-clone"]) {
    expect(screen.getByTestId(id)).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByTestId(id));
  }
  expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
});

// A cold project cache must not strand the managing-connection link.
it.each(["named", "missing", "error"])("resolves a cold connection link: %s", async (mode) => {
  const server = serve({ links: [slackLink("connection-1", "C0EXAMPLE", "support")] });
  server.ownedProjects = mode === "missing" ? [] : server.ownedProjects;
  server.refuseProjects = mode === "error";
  server.taskRows = [
    {
      ...sourceAutomation(),
      project_id: null,
      id: "cold-watcher",
      name: "Cold watcher",
      managed_by: {
        kind: "slack_binding",
        project_id: PROJECT_ID,
        connection_id: "connection-1",
        provider: "slack",
        watcher: "current",
        slack_channel_id: "C0EXAMPLE",
        run_blocked_reason: null,
      },
    },
  ];
  mount(
    <SidebarDataProvider>
      <>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
          <Route path="/projects/:name" element={<ConnectionsView />} />
        </Routes>
        <ConnectionRoute />
      </>
    </SidebarDataProvider>,
    "/tasks/cold-watcher",
    CONNECTIONS_INFO,
  );
  const link = await screen.findByRole("link", { name: "Manage in Connections" });
  expect(server.requests).not.toContain("GET /v1/sessions/projects");
  await userEvent.setup().click(link);
  const dialog = await screen.findByRole("dialog", { name: "Connections · Slack channels" });
  const binding = await within(dialog).findByText("#support");
  expect(binding.closest("li")).toHaveAttribute("aria-current", "true");
  expect(screen.getByLabelText("Connection path")).toHaveTextContent(
    `/projects/${mode === "named" ? "Payments" : PROJECT_ID}`,
  );
  expect(server.requests).toContain("GET /v1/sessions/projects");
});

// Resolve only the requested channel, preserving manual paging outside deep links.
it.each(["later", "missing", "ordinary"])("pages Slack channel links: %s", async (mode) => {
  const server = serve({
    links: [
      slackLink("first", "C0FIRST", "first"),
      slackLink("second", "C0SECOND", "second"),
      slackLink("third", "C0THIRD", "third"),
    ],
  });
  server.linkPageSize = 1;
  let release!: () => void;
  server.linkPageGate = new Promise<void>((resolve) => {
    release = resolve;
  });
  mount(
    <ConnectionsView />,
    mode === "ordinary"
      ? "/projects/Payments"
      : `/projects/Payments?connections=slack&connection=${mode === "later" ? "second" : "absent"}`,
    CONNECTIONS_INFO,
  );
  if (mode === "ordinary") await openSlackConnections();
  await screen.findByText("#first");
  if (mode !== "ordinary") await waitFor(() => expect(server.linkQueries).toEqual([null, "1"]));
  expect(screen.queryByText(/This connection no longer exists/)).toBeNull();
  await act(async () => release());
  if (mode === "later") {
    const binding = await screen.findByText("#second");
    expect(binding.closest("li")).toHaveAttribute("aria-current", "true");
    expect(binding.closest("li")).toHaveClass("ring-2");
    expect(server.linkQueries).toEqual([null, "1"]);
    expect(screen.queryByText("#third")).toBeNull();
  } else if (mode === "missing") {
    expect(await screen.findByText(/This connection no longer exists/)).toBeVisible();
    expect(server.linkQueries).toEqual([null, "1", "2"]);
  } else {
    expect(server.linkQueries).toEqual([null]);
    expect(screen.getByRole("button", { name: "Show more" })).toBeVisible();
  }
});

// Missing ownership metadata must use the binding, including its pause and repair locks.
it.each(["omitted", "null"] as const)(
  "keeps a Slack watcher locked through list and direct detail when managed_by is %s",
  async (ownership) => {
    const binding = {
      ...slackLink("a".repeat(32), "C0FACTORY", "legacy"),
      manager_task_id: "legacy-watcher",
      desired_state: "paused" as const,
      manager_operation_pending: true,
    };
    const server = serve({ links: [binding] });
    server.taskRows = [
      {
        ...sourceAutomation(),
        ...factorySlackManager,
        id: "legacy-watcher",
        name: "Legacy watcher",
        timezone: "UTC",
        ...(ownership === "null" ? { managed_by: null } : {}),
        prompt: factorySlackManager.prompt
          .replaceAll("1".repeat(32), PROJECT_ID)
          .replaceAll("2".repeat(32), "a".repeat(32)),
      },
    ];
    const view = mount(
      <SidebarDataProvider>
        <TasksPage />
      </SidebarDataProvider>,
      "/tasks",
      CONNECTIONS_INFO,
    );
    await screen.findByTestId("scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    for (const id of ["task-edit", "task-delete", "task-pause-toggle", "task-run-now"]) {
      expect(screen.getByTestId(id)).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(screen.getByTestId(id));
    }
    view.unmount();
    mount(
      <SidebarDataProvider>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </SidebarDataProvider>,
      "/tasks/legacy-watcher",
      CONNECTIONS_INFO,
    );
    await screen.findByText("No runs yet.");
    for (const id of [
      "task-detail-edit",
      "task-detail-delete",
      "task-detail-pause-toggle",
      "task-detail-run-now",
    ]) {
      expect(screen.getByTestId(id)).toBeDisabled();
      fireEvent.click(screen.getByTestId(id));
    }
    expect(server.requests).toContain(`GET ${LINKS}`);
    expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
  },
);

it("keeps a Slack-marked automation editable when its link names another watcher", async () => {
  const { row, link } = staleSlackWatcher();
  const server = serve({ links: [link] });
  server.taskRows = [row];
  const view = mount(
    <SidebarDataProvider>
      <TasksPage />
    </SidebarDataProvider>,
    "/tasks",
    CONNECTIONS_INFO,
  );
  await screen.findByTestId("scheduled-task-row");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
  for (const id of ["task-edit", "task-delete", "task-pause-toggle"]) {
    expect(screen.getByTestId(id)).not.toHaveAttribute("aria-disabled");
  }
  fireEvent.click(screen.getByTestId("task-edit"));
  expect(await screen.findByTestId("task-name-input")).toHaveValue(row.name);
  expect(server.requests).toContain(`GET ${LINKS}`);
});

// A conflict explains connection policy and refreshes existing observers without per-row reads.
it.each(
  (["list", "detail", "project"] as const).flatMap((surface) =>
    [true, false].map((managed) => ({ surface, managed })),
  ),
)("shows the Run now conflict on $surface, managed=$managed", async ({ surface, managed }) => {
  const server = serve();
  server.runConflict = `${surface}: this watcher is being repaired; retry when repair finishes.`;
  const row = managedWatcherRow("jira");
  server.taskRows = [
    {
      ...row,
      prompt: "Summarize open work.",
      managed_by: managed ? row.managed_by : null,
    },
  ];
  const view = mount(
    <>
      <SidebarDataProvider>
        {surface === "list" ? (
          <TasksPage />
        ) : surface === "detail" ? (
          <Routes>
            <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        ) : (
          <FactoryProjectAutomations
            projectId={PROJECT_ID}
            projectName="Payments"
            owner
            focusOnOpen={false}
            onClose={() => undefined}
          />
        )}
      </SidebarDataProvider>
      <Toaster />
    </>,
    surface === "detail" ? "/tasks/managed-watcher" : "/tasks",
    CONNECTIONS_INFO,
  );
  await screen.findByTestId(surface === "detail" ? "task-detail-page" : "scheduled-task-row");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  const read =
    surface === "detail" ? "GET /v1/scheduled-tasks/managed-watcher" : "GET /v1/scheduled-tasks";
  const before = server.requests.filter((request) => request === read).length;
  if (surface !== "detail") {
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
  }
  fireEvent.click(
    screen.getByTestId(surface === "detail" ? "task-detail-run-now" : "task-run-now"),
  );
  expect(
    await screen.findByText(managed ? server.runConflict : "This run is already in progress"),
  ).toBeVisible();
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(server.requests.filter((request) => request === read)).toHaveLength(
    before + (managed ? 1 : 0),
  );
  expect(server.requests.filter((request) => request.startsWith("POST "))).toEqual([
    "POST /v1/scheduled-tasks/managed-watcher/run",
  ]);
});

// Rules are independent of watcher tasks; list paging never issues item reads.
it("lists a rule with a missing watcher and pages only on Show more", async () => {
  const server = serve();
  server.rulePageSize = 1;
  server.ruleRows = [connectionRule("jira"), connectionRule("jira", false, "other-rule")];
  mount(<ConnectionsView owner={false} />, "/projects/Payments", CONNECTIONS_INFO);
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  const provider = await screen.findByRole("region", { name: "Jira" });
  fireEvent.click(within(provider).getByRole("button", { name: "View connections" }));
  expect(await within(provider).findByText("Target jira rule")).toBeVisible();
  expect(within(provider).getByText("Health: Needs repair")).toBeVisible();
  expect(within(provider).queryByText("Other rule")).toBeNull();
  expect(server.ruleQueries).toHaveLength(1);
  expect(server.ruleQueries[0].get("provider")).toBe("jira");
  expect(server.ruleQueries[0].get("limit")).toBe("50");
  fireEvent.click(within(provider).getByRole("button", { name: "Show more" }));
  expect(await within(provider).findByText("Other rule")).toBeVisible();
  expect(server.ruleQueries).toHaveLength(2);
  expect(server.ruleQueries[1].get("after")).toBe("cursor:connection-1");
  expect(server.requests.filter((request) => request.includes("/connections/rules/"))).toHaveLength(
    0,
  );
  expect(server.requests.filter((request) => /^(POST|PATCH|DELETE) /.test(request))).toEqual([]);
});

// Transient failures and unclassified 404s preserve the deep link until an explicit retry.
it.each(["unavailable", "network", "malformed", "unclassified404", "detail404"] as const)(
  "keeps a structured connection selected for retry after %s",
  async (failure) => {
    const server = serve();
    server.ruleRows = [connectionRule("linear")];
    server.ruleFailure = failure;
    const view = mount(
      <>
        <ConnectionsView owner={false} />
        <ConnectionRoute />
      </>,
      "/projects/Payments?connections=linear&connection=connection-1&tab=summary",
      CONNECTIONS_INFO,
    );
    expect(
      await screen.findByText("Couldn't load connection details. Please retry."),
    ).toBeVisible();
    expect(
      screen.queryByText("This server may need an update to show connection details.") !== null,
    ).toBe(failure === "unclassified404" || failure === "detail404");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(screen.getByLabelText("Connection route")).toHaveTextContent("connection=connection-1");
    expect(screen.queryByText("This connection no longer exists.")).toBeNull();
    expect(
      server.requests.filter((request) => request.endsWith("/rules/connection-1")),
    ).toHaveLength(1);
    server.ruleFailure = null;
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
    const selected = await screen.findByText("Target linear rule");
    expect(selected.closest("li")).toHaveAttribute("aria-current", "true");
    expect(
      server.requests.filter((request) => request.endsWith("/rules/connection-1")),
    ).toHaveLength(2);
    expect(server.ruleQueries).toHaveLength(1);
    await waitFor(() =>
      expect(screen.getByLabelText("Connection route")).toHaveTextContent("?tab=summary"),
    );
  },
);

it("keeps a dismissed failed connection link closed across phone parent rerenders", async () => {
  const server = serve();
  server.ruleFailure = "unavailable";
  function PhoneConnections() {
    const [open, setOpen] = useState(false);
    const [revision, setRevision] = useState(0);
    return (
      <>
        <button type="button" onClick={() => setOpen(true)}>
          Connections
        </button>
        <button type="button" onClick={() => setRevision(revision + 1)}>
          Rerender {revision}
        </button>
        <FactoryConnectionsMenu
          projectId={PROJECT_ID}
          projectName="Payments"
          initialStage={STAGES[0]}
          owner={false}
          slackAvailable
          panel={{
            open,
            onOpenChange: (next) => setOpen(next),
            onCloseAutoFocus: (event) => event.preventDefault(),
          }}
        />
      </>
    );
  }
  mount(
    <PhoneConnections />,
    "/projects/Payments?connections=jira&connection=connection-1",
    CONNECTIONS_INFO,
  );
  expect(await screen.findByText("Couldn't load connection details. Please retry.")).toBeVisible();
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Rerender 0" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Connections" }));
  expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
});

it("honors Retry-After without retrying a throttled rule automatically", async () => {
  const server = serve();
  server.ruleFailure = "throttled";
  server.ruleRows = [connectionRule("github")];
  const view = mount(
    <>
      <ConnectionsView owner={false} />
      <ConnectionRoute />
    </>,
    "/projects/Payments?connections=github&connection=connection-1",
    CONNECTIONS_INFO,
  );
  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(retry).toBeDisabled();
  await userEvent.setup().click(retry);
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByLabelText("Connection route")).toHaveTextContent("connection=connection-1");
  expect(server.requests.filter((request) => request.endsWith("/rules/connection-1"))).toHaveLength(
    1,
  );
  expect(retry).toBeDisabled();
});

it("waits for server info before resolving a structured deep link", async () => {
  const server = serve();
  mount(
    <ConnectionsView owner={false} />,
    "/projects/Payments?connections=pagerduty&connection=connection-1",
    "loading",
  );
  await act(async () => undefined);
  expect(server.requests.filter((request) => request.includes("/connections/rules"))).toHaveLength(
    0,
  );
});

// Explicit server policy overrides task state on every automation surface.
it.each(
  WATCHER_PROVIDERS.flatMap((provider) =>
    (["blocked", "owner", "viewer"] as const).map((mode) => ({ provider, mode })),
  ),
)("uses the $provider Run now policy for $mode", async ({ provider, mode }) => {
  const reason = `Repair the ${provider} connection before running this watcher.`;
  const allowed = mode === "owner";
  const user = userEvent.setup();
  await inOrder(["list", "detail", "project"] as const, async (surface) => {
    const server = serve();
    const row = managedWatcherRow(provider);
    server.taskRows = [
      {
        ...row,
        state: allowed ? "paused" : "active",
        viewer_role: mode === "viewer" ? "viewer" : "owner",
        managed_by: {
          ...row.managed_by,
          watcher: allowed ? "retiring" : "current",
          run_blocked_reason: mode === "blocked" ? reason : null,
        },
      },
    ];
    const view = mount(
      <SidebarDataProvider>
        {surface === "list" ? (
          <TasksPage />
        ) : surface === "detail" ? (
          <Routes>
            <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
          </Routes>
        ) : (
          <FactoryProjectAutomations
            projectId={PROJECT_ID}
            projectName="Payments"
            owner
            focusOnOpen={false}
            onClose={() => undefined}
          />
        )}
      </SidebarDataProvider>,
      surface === "detail" ? "/tasks/managed-watcher" : "/tasks",
      CONNECTIONS_INFO,
    );
    await screen.findByTestId(surface === "detail" ? "task-detail-page" : "scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    if (surface !== "detail") {
      fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    }
    const run = screen.getByTestId(surface === "detail" ? "task-detail-run-now" : "task-run-now");
    if (allowed) {
      if (surface === "detail") expect(run).toBeEnabled();
      else expect(run).not.toHaveAttribute("aria-disabled");
      await user.click(run);
      await waitFor(() =>
        expect(
          server.requests.filter(
            (request) => request === "POST /v1/scheduled-tasks/managed-watcher/run",
          ),
        ).toHaveLength(1),
      );
    } else {
      if (surface === "detail") expect(run).toBeDisabled();
      else expect(run).toHaveAttribute("aria-disabled", "true");
      await user.click(surface === "detail" ? run.parentElement! : run);
      if (mode === "blocked")
        expect(await screen.findByText(reason, { exact: true })).toBeVisible();
      expect(server.requests.filter((request) => request.endsWith("/run"))).toHaveLength(0);
    }
    view.unmount();
  });
});

it("keeps the current and active Run now rule when the server omits the reason", async () => {
  const server = serve();
  const row = managedWatcherRow("slack");
  const ownership: Record<string, unknown> = { ...row.managed_by };
  delete ownership.run_blocked_reason;
  server.taskRows = [{ ...row, managed_by: ownership }];
  const view = mount(
    <SidebarDataProvider>
      <Routes>
        <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
      </Routes>
    </SidebarDataProvider>,
    "/tasks/managed-watcher",
    CONNECTIONS_INFO,
  );
  const run = await screen.findByTestId("task-detail-run-now");
  expect(run).toBeEnabled();
  await userEvent.setup().click(run);
  await waitFor(() =>
    expect(server.requests.filter((request) => request.endsWith("/run"))).toHaveLength(1),
  );
  server.taskRows = [
    { ...row, state: "paused", managed_by: { ...ownership, watcher: "retiring" } },
  ];
  await act(() => view.client.invalidateQueries({ queryKey: ["scheduled-task", row.id] }));
  await waitFor(() => expect(screen.getByTestId("task-detail-run-now")).toBeDisabled());
  await userEvent.setup().click(screen.getByTestId("task-detail-run-now").parentElement!);
  expect(server.requests.filter((request) => request.endsWith("/run"))).toHaveLength(1);
});

it("keeps a fetched rule selected when its list reports not_found", async () => {
  const server = serve();
  server.ruleRows = [connectionRule("jira", true)];
  server.ruleListMissing = true;
  server.taskRows = [managedWatcherRow("jira")];
  const view = mount(
    <>
      <ConnectionsView />
      <ConnectionRoute />
    </>,
    "/projects/Payments?connections=jira&connection=connection-1",
    CONNECTIONS_INFO,
  );
  const selected = await screen.findByText("Target jira rule");
  expect(selected.closest("li")).toHaveAttribute("aria-current", "true");
  expect(screen.getByText("Health: Needs repair")).toBeVisible();
  expect(await screen.findByText("Couldn't load connection details. Please retry.")).toBeVisible();
  expect(screen.queryByText("This connection no longer exists.")).toBeNull();
  expect(screen.getByLabelText("Connection route")).toHaveTextContent("connection=connection-1");
  await waitFor(() => expect(view.client.isFetching()).toBe(0));
  expect(screen.queryByText(/Loading connection|Loading your automations/)).toBeNull();
  expect(server.requests.filter((request) => request.includes("/slack/links"))).toHaveLength(0);
  server.ruleListMissing = false;
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(screen.getByText("Target jira rule").closest("li")).toHaveAttribute(
    "aria-current",
    "true",
  );
});

it("keeps a Slack paging failure retriable until the selected channel loads", async () => {
  const server = serve({
    links: [slackLink("first", "C0FIRST", "first"), slackLink("later", "C0LATER", "later")],
  });
  server.linkPageSize = 1;
  server.failLaterSlackPage = true;
  mount(
    <ConnectionsView />,
    "/projects/Payments?connections=slack&connection=later",
    CONNECTIONS_INFO,
  );
  const dialog = await screen.findByRole("dialog", { name: "Connections · Slack channels" });
  expect(await within(dialog).findByText(/Couldn’t refresh linked channels/)).toBeVisible();
  expect(screen.queryByText(/This connection no longer exists/)).toBeNull();
  expect(within(dialog).getByText("#first")).toBeVisible();
  expect(server.linkQueries).toEqual([null, "1"]);
  server.failLaterSlackPage = false;
  await userEvent.setup().click(within(dialog).getByRole("button", { name: "Try again" }));
  const selected = await within(dialog).findByText("#later");
  expect(selected.closest("li")).toHaveAttribute("aria-current", "true");
  expect(server.linkQueries).toEqual([null, "1", "1"]);
});

function inOrder<Value>(values: readonly Value[], visit: (value: Value) => Promise<void>) {
  return values.reduce((previous, value) => previous.then(() => visit(value)), Promise.resolve());
}

// A watcher the server still owns must explain a refused action even when managed_by is missing.
it.each(
  (["list", "detail"] as const).flatMap((surface) =>
    (["pause", "resume", "delete"] as const).map((action) => ({ surface, action })),
  ),
)(
  "explains a refused $action on $surface for an unmanaged watcher",
  async ({ surface, action }) => {
    const { row, link } = staleSlackWatcher();
    const server = serve({ links: [link] });
    const message = "This automation is managed by a connection. Use Connections to manage it.";
    server.taskActionConflict = message;
    server.runConflict = message;
    server.taskRows = [
      {
        ...row,
        state: action === "resume" ? "paused" : "active",
      },
    ];
    const detail = surface === "detail";
    const view = mount(
      <>
        <SidebarDataProvider>
          {detail ? (
            <Routes>
              <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
            </Routes>
          ) : (
            <TasksPage />
          )}
        </SidebarDataProvider>
        <Toaster />
      </>,
      detail ? "/tasks/managed-watcher" : "/tasks",
      CONNECTIONS_INFO,
    );
    await screen.findByTestId(detail ? "task-detail-page" : "scheduled-task-row");
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    if (!detail) fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    const control = action === "delete" ? "delete" : "pause-toggle";
    fireEvent.click(screen.getByTestId(`${detail ? "task-detail" : "task"}-${control}`));
    expect(await screen.findByTestId("toast")).toHaveTextContent(message);
    expect(screen.getByTestId("toast").textContent).toBe(message);
  },
);
