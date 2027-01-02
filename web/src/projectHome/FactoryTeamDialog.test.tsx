// Guards Factory Team editing, permissions and role-session navigation.
import { toast } from "sonner";
import type * as SidebarData from "@/hooks/useSidebarData";
import type * as NewChatModule from "@/shell/NewChatDialog";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import {
  factoryKeys,
  previousSessionHref,
  startIdentitySession,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { SLICE_KEY_HEADER } from "@/lib/routingKey";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import {
  APPROVAL_SKIPPING_MODES,
  OWNER_ONLY_OVERRIDE_KEYS,
  identityPermissionModes,
  IdentitySessionSettings,
} from "./FactoryIdentitySettings";
import { useFactoryProject } from "./useFactoryProject";
import { FactoryOptInField } from "./FactoryOptInField";
import { ROLE_TEMPLATES, SETTINGS_NOTE, SNAPSHOT_NOTE, teamAccess } from "./FactoryTeamDialog";

vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: vi.fn() }));
vi.mock("@/shell/NewChatDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof NewChatModule>()),
  NewChatLandingScreen: () => null,
}));
vi.mock("@/projectHome/ProjectKanbanBoard", () => ({
  ProjectKanbanBoard: () => <p data-testid="sessions-board">Sessions</p>,
}));
vi.mock("@/hooks/useSidebarData", async (original) => ({
  ...(await original<typeof SidebarData>()),
  useSidebarData: () => ({ mine: { data: { pages: [] } } }),
}));
const AGENTS = [
  {
    id: "ag_claude",
    name: "claude-native-ui",
    display_name: "Claude Code",
    harness: "claude-native",
  },
  { id: "ag_codex", name: "codex-native-ui", display_name: "Codex", harness: "codex-native" },
  { id: "ag_cursor", name: "cursor-native-ui", display_name: "Cursor", harness: "cursor-native" },
  { id: "ag_devin", name: "devin-native-ui", display_name: "Devin", harness: "devin-native" },
].map((agent) => ({ description: null, skills: [], ...agent }));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const REVIEWER_ID = "11111111111111111111111111111111";
const DESIGNER_ID = "22222222222222222222222222222222";
const LIVE_SESSION = "conv_live";
const NEW_SESSION = "conv_new";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
// Every Factory route a project home could call; none may be called while it's off.
const FACTORY_ROUTE = /\/factory\b|\/tickets\b|\/read-state\b|\/identities\b|\/kpis\b/;
/** The id the fake server gives the next role a test creates. */
const CREATED_ID = "33333333333333333333333333333333";
const VIEWER = 1;
const EDITOR = 2;
const MANAGER = 3;
const OWNER = 4;

interface Recorded {
  method: string;
  path: string;
  body: string | undefined;
}

type Reply = [status: number, body: unknown];

function identity(overrides: Record<string, unknown>) {
  return {
    object: "project.identity",
    project_id: PROJECT_ID,
    is_lead: false,
    instructions: "",
    session_overrides: {},
    agent_id: null,
    active_session_id: null,
    created_by_session_id: null,
    created_at: 1_700_000_000,
    updated_at: null,
    router: false,
    reviewer: false,
    retired: null,
    ...overrides,
  };
}

const LEAD = identity({
  id: "orchestrator",
  name: "Lead",
  is_lead: true,
  router: true,
  instructions: "Batch reviews into one summary.",
});
const REVIEWER = identity({ id: REVIEWER_ID, name: "Reviewer", reviewer: true });
const DESIGNER = identity({
  id: DESIGNER_ID,
  name: "Designer",
  instructions: "Own the layouts.",
});

/**
 * A server for one Factory project named Payments: the caller's own when `owned`,
 * else shared with them at `level`. `override` answers a request first.
 */
function serve({
  owned,
  optedIn = true,
  mandate = "Keep payments safe.",
  level = OWNER,
  identities = [LEAD, REVIEWER, DESIGNER],
  reviewerIds: initialReviewerIds,
  reviewStage,
  workRules,
  override,
  projectConfig = {},
  betaAvailable = false,
  leadSessionControls = true,
  creatorControls,
}: {
  owned: boolean;
  projectConfig?: Record<string, unknown>;
  betaAvailable?: boolean;
  leadSessionControls?: boolean;
  creatorControls?: boolean;
  optedIn?: boolean;
  mandate?: string;
  level?: number;
  identities?: unknown[];
  reviewerIds?: string[];
  reviewStage?: string | null;
  workRules?: FactoryWorkRules;
  override?: (
    method: string,
    path: string,
    body: unknown,
    headers: Headers,
    search: URLSearchParams,
  ) => Reply | undefined | Promise<Reply | undefined>;
}): Recorded[] {
  const recorded: Recorded[] = [];
  let reviewerIds = initialReviewerIds;
  let storedIdentities = identities;
  let enabled = optedIn;
  let routerId =
    (identities as { id: string; router?: boolean }[]).find((role) => role.router)?.id ?? null;
  let reviewerId =
    reviewerIds !== undefined
      ? (reviewerIds[0] ?? null)
      : ((identities as { id: string; reviewer?: boolean }[]).find((role) => role.reviewer)?.id ??
        null);
  const settings = {
    project_id: PROJECT_ID,
    enabled: true,
    mandate,
    stages: { stages: [{ id: "open", name: "Open" }], initial_stage_id: "open" },
    ...(reviewStage !== undefined && { review_stage: reviewStage }),
    ...(workRules !== undefined && { work_rules: workRules }),
    permission_level: owned ? MANAGER : level,
    beta_available: betaAvailable,
    ...(creatorControls !== undefined && { creator_controls: creatorControls }),
  };
  const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
  async function answer(
    method: string,
    path: string,
    body: unknown,
    search: URLSearchParams,
    headers: Headers,
  ): Promise<Reply> {
    const fromOverride = await override?.(method, path, body, headers, search);
    if (fromOverride) return fromOverride;
    if (path === "/v1/agents") return [200, list(search.has("scope") ? [] : AGENTS)];
    if (path === "/v1/harnesses") return [200, list([])];
    if (path === "/v1/sessions/projects") {
      return [200, owned ? [{ id: PROJECT_ID, name: "Payments" }] : []];
    }
    if (path === "/v1/factory/shared-projects") {
      const shared = { id: PROJECT_ID, name: "Payments", shared: true, permission_level: level };
      return [200, list(owned ? [] : [shared])];
    }
    if (path === PROJECT) {
      return [
        200,
        {
          id: PROJECT_ID,
          name: "Payments",
          config:
            owned || creatorControls ? { factory: { enabled: optedIn }, ...projectConfig } : {},
        },
      ];
    }
    if (path === `${PROJECT}/factory`) {
      if (method === "PUT") enabled = (body as { enabled: boolean }).enabled;
      return method === "PUT" || enabled
        ? [200, { ...settings, enabled }]
        : [404, { error: { code: "not_found", message: "Off" } }];
    }
    if (path === `${PROJECT}/factory/router` || path === `${PROJECT}/factory/reviewer`) {
      const selected = (body as { identity_id: string | null }).identity_id;
      if (path.endsWith("/router")) routerId = selected ?? "orchestrator";
      else {
        if (reviewerIds !== undefined) {
          reviewerIds = (body as { identity_ids: string[] }).identity_ids;
          reviewerId = reviewerIds[0] ?? null;
        } else reviewerId = selected;
      }
      storedIdentities = (storedIdentities as { id: string }[]).map((role) => ({
        ...role,
        router: role.id === routerId,
        reviewer: reviewerIds?.includes(role.id) ?? role.id === reviewerId,
      }));
      return [
        200,
        {
          identity_id: path.endsWith("/router") ? routerId : reviewerId,
          ...(reviewerIds !== undefined && { identity_ids: reviewerIds }),
        },
      ];
    }
    if (path === `${PROJECT}/factory/settings` && method === "PATCH") {
      return [200, { ...settings, ...(body as object) }];
    }
    if (path.startsWith(`${PROJECT}/tickets`) || path === `${PROJECT}/read-state`) {
      return [200, path.endsWith("/summary") ? { stages: [] } : list([])];
    }
    if (path === `${PROJECT}/identities` && method === "POST") {
      const created = identity({ id: CREATED_ID, ...(body as object) });
      storedIdentities = [...storedIdentities, created];
      return [201, created];
    }
    if (path === `${PROJECT}/identities` && method === "GET") {
      return [
        200,
        {
          ...list(storedIdentities),
          ...(leadSessionControls && { lead_session_controls: true }),
          router_identity_id: routerId,
          reviewer_identity_id: reviewerId,
          ...(reviewerIds !== undefined && { reviewer_identity_ids: reviewerIds }),
        },
      ];
    }
    const match = new RegExp(`^${PROJECT}/identities/([^/]+)(/.*)?$`).exec(path);
    if (match) {
      const [, id, rest = ""] = match;
      const found = (storedIdentities as { id: string }[]).find((item) => item.id === id) ?? {};
      if (rest === "/session") {
        return [200, { identity_id: id, session_id: NEW_SESSION, created: true }];
      }
      if (rest === "" && method === "DELETE") {
        storedIdentities = (storedIdentities as { id: string }[]).filter((item) => item.id !== id);
        return [200, { id, deleted: true }];
      }
      if ((rest === "" && method === "PATCH") || rest === "/retire" || rest === "/restore") {
        let next = { ...found, ...(body as object) };
        if (rest === "/retire")
          next = {
            ...found,
            retired: { retired_at: 1, reason: (body as { reason: string }).reason },
          };
        if (rest === "/restore") next = { ...found, retired: null };
        storedIdentities = (storedIdentities as { id: string }[]).map((item) =>
          item.id === id ? next : item,
        );
        return [200, next];
      }
    }
    return [404, { error: { code: "not_found", message: "Not found." } }];
  }
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const raw = typeof init?.body === "string" ? init.body : undefined;
      recorded.push({ method, path: `${url.pathname}${url.search}`, body: raw });
      const [status, reply] = await answer(
        method,
        url.pathname,
        raw === undefined ? undefined : JSON.parse(raw),
        url.searchParams,
        new Headers(init?.headers),
      );
      return new Response(JSON.stringify(reply), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return recorded;
}

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}</output>;
}

function renderHome(
  factory = true,
  showSettings = false,
  factoryAvailable = factory,
  smartRouting = true,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          factory_available: factoryAvailable,
          smart_routing_enabled: smartRouting,
          features: { factory },
        }}
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <Routes>
              <Route
                path="/projects/:projectName"
                element={
                  <>
                    <ProjectHomePage />
                    {showSettings && <FactoryOptInField projectId={PROJECT_ID} />}
                  </>
                }
              />
              <Route path="/c/:sessionId" element={<p>Session page</p>} />
            </Routes>
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

function renderSettings(agentId: string | null, overrides: Record<string, unknown>) {
  const changed = vi.fn();
  function Settings() {
    const [agent, setAgent] = useState(agentId);
    const [settings, setSettings] = useState(overrides);
    const [agentChanged, setAgentChanged] = useState(false);
    return (
      <IdentitySessionSettings
        projectId={PROJECT_ID}
        agentId={agent}
        overrides={settings}
        agentChanged={agentChanged}
        onChange={(next) => {
          changed(next);
          setSettings(next);
        }}
        onAgentChange={(next) => {
          setAgent(next);
          setAgentChanged(true);
        }}
        agentSelectionSupported
        creatorControls
        canEdit
      />
    );
  }
  const view = render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <Settings />
    </QueryClientProvider>,
  );
  return Object.assign(view.container, { changed });
}

function renderOptIn(factory: boolean) {
  return render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory } }}
      >
        <MemoryRouter>
          <FactoryOptInField projectId={PROJECT_ID} />
          <LocationProbe />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

/**
 * Opens Agent teams on the Lead through the rail's Team panel, opening the panel unless it's
 * already open; most tests read its settings, so this unfolds them too.
 */
async function openTeam({ unfold = true }: { unfold?: boolean } = {}) {
  if (!screen.queryByRole("tabpanel", { name: "Team" }))
    fireEvent.click(await screen.findByRole("tab", { name: "Team" }));
  const panel = await screen.findByRole("tabpanel", { name: "Team" });
  fireEvent.click(within(panel).getByRole("button", { name: "Edit team" }));
  const editor = await screen.findByTestId("factory-team-editor");
  const dialog = editor.closest<HTMLElement>('[role="dialog"]') ?? editor;
  await within(dialog).findByRole("navigation", { name: "Team" });
  if (unfold) unfoldSettings(dialog);
  return dialog;
}

/** Opens a nav entry, unfolding its Agent & model settings as `openTeam` does. */
function pick(dialog: HTMLElement, name: string) {
  fireEvent.click(within(within(dialog).getByRole("navigation")).getByRole("button", { name }));
  unfoldSettings(dialog);
}

function unfoldSettings(dialog: HTMLElement) {
  for (const toggle of within(dialog).queryAllByRole("button", { name: /^Agent & model/ })) {
    if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
  }
}

const writes = (recorded: Recorded[]) => recorded.filter((call) => call.method !== "GET");

/** The Lead's instructions are its Charter; every other role's are its Instructions. */
const fieldFor = (memberName: string) => (memberName === "Lead" ? "Charter" : "Instructions");

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** A settings select once it can be used: owner selects wait for the project's config. */
async function enabledSelect(dialog: HTMLElement, label: string): Promise<HTMLElement> {
  const select = within(dialog).getByLabelText(label, { selector: "button" });
  await waitFor(() => expect(select).toBeEnabled());
  return select;
}

async function pickOption(dialog: HTMLElement, label: string, option: string) {
  fireEvent.pointerDown(await enabledSelect(dialog, label), {
    button: 0,
    pointerType: "mouse",
  });
  const listbox = await screen.findByRole("listbox");
  fireEvent.click(within(listbox).getByRole("option", { name: option }));
}

async function optionsOf(dialog: HTMLElement, label: string): Promise<string[]> {
  fireEvent.pointerDown(await enabledSelect(dialog, label), {
    button: 0,
    pointerType: "mouse",
  });
  const listbox = await screen.findByRole("listbox");
  const options = within(listbox).getAllByRole("option");
  const labels = options.map((option) => option.textContent);
  fireEvent.keyDown(options[0], { key: "Escape" });
  return labels;
}

/** A role the owner gave its own agent and placement. */
const PLACED = {
  ...DESIGNER,
  effective_harness: "codex-native",
  agent_id: "ag_codex",
  session_overrides: {
    permission_mode: "approve-for-me",
    workspace: "/work/design",
    model: "gpt-5",
  },
};

describe("a role's session settings", () => {
  it.each(["Lead", "Designer"])(
    "saves and clears the owner's harness for %s over a project harness",
    async (name) => {
      const recorded = serve({
        owned: true,
        projectConfig: { agent_id: "ag_claude", harness: "claude-native", permission_mode: "plan" },
        identities: [
          {
            ...LEAD,
            session_overrides: { permission_mode: "plan", model: "opus", effort: "high" },
          },
          {
            ...DESIGNER,
            session_overrides: { permission_mode: "plan", model: "opus", effort: "high" },
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      if (name !== "Lead") pick(dialog, name);
      await pickOption(dialog, "Agent", "Codex");
      expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent("Project default");
      expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await within(dialog).findByTestId("factory-team-saved");
      expect(writes(recorded)).toHaveLength(1);
      expect(writes(recorded)[0].path).toBe(
        `${PROJECT}/identities/${name === "Lead" ? "orchestrator" : DESIGNER_ID}`,
      );
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        agent_id: "ag_codex",
        session_overrides: { harness: "codex-native" },
      });
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent("Codex");
      await pickOption(dialog, "Agent", "Project default (Claude Code)");
      expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(
        "Project default (Plan)",
      );
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(2));
      expect(JSON.parse(writes(recorded)[1].body!)).toEqual({
        agent_id: null,
        session_overrides: {},
      });
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent("Project default");
    },
  );

  it("shows decorative agent icons without changing option names or requesting more data", async () => {
    const recorded = serve({
      owned: true,
      projectConfig: { agent_id: "ag_claude" },
      override: (_, path) =>
        path === "/v1/agents"
          ? [
              200,
              {
                data: [
                  ...AGENTS,
                  { id: "ag_opencode", name: "opencode-native-ui", harness: "opencode-native" },
                  { id: "ag_pi", name: "pi-native-ui", harness: "pi-native" },
                  { id: "ag_custom", name: "custom agent", harness: null },
                ],
              },
            ]
          : undefined,
    });
    const settings = renderSettings("ag_codex", {});
    const trigger = within(settings).getByRole("combobox", { name: "Agent" });
    await waitFor(() => expect(trigger).toBeEnabled());
    expect(trigger.querySelector('[data-harness-icon="codex"]')).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    fireEvent.pointerDown(trigger, { button: 0, pointerType: "mouse" });
    await screen.findAllByRole("option");
    for (const [name, harness] of [
      ["Project default (Claude Code)", "claude"],
      ["Claude Code", "claude"],
      ["Codex", "codex"],
      ["Cursor", "cursor"],
      ["OpenCode", "opencode"],
      ["Pi", "pi"],
      ["Devin", "devin"],
    ]) {
      const option = screen.getByRole("option", { name });
      const icon = option.querySelector(`[data-harness-icon="${harness}"]`);
      expect(icon).toHaveAttribute("aria-hidden", "true");
      if (icon?.tagName === "IMG") expect(icon).toHaveAttribute("alt", "");
      expect(within(option).queryByRole("img")).not.toBeInTheDocument();
    }
    const custom = screen.getByRole("option", { name: "Custom agent" });
    expect(custom.querySelector("svg.lucide-bot")).toHaveAttribute("aria-hidden", "true");
    expect(screen.getAllByRole("option")).toHaveLength(8);
    expect(recorded.filter((call) => call.path === "/v1/agents")).toHaveLength(1);
  });

  it.each([{}, { agent_id: "ag_missing" }])(
    "leaves Project default without an icon when its agent is unavailable (%j)",
    async (projectConfig) => {
      serve({ owned: true, projectConfig });
      const settings = renderSettings(null, {});
      const trigger = within(settings).getByRole("combobox", { name: "Agent" });
      await waitFor(() => expect(trigger).toBeEnabled());
      fireEvent.pointerDown(trigger, { button: 0, pointerType: "mouse" });
      const option = await screen.findByRole("option", { name: "Project default" });
      expect(option.querySelector("img, [data-harness-icon], .lucide-bot")).toBeNull();
    },
  );

  it("keeps ownership separate from a management-or-higher permission level", () => {
    expect(teamAccess(false, OWNER)).toEqual({ owner: false, canManage: true });
    expect(teamAccess(false, EDITOR)).toEqual({ owner: false, canManage: false });
  });

  it("never offers a mode that skips approval, for any harness", () => {
    for (const harness of [
      "claude-native",
      "codex-native",
      "cursor-native",
      "devin-native",
      "native-claude",
    ]) {
      const offered = identityPermissionModes(harness).map((mode) => mode.value);
      expect(offered.length).toBeGreaterThan(0);
      expect(offered.filter((mode) => APPROVAL_SKIPPING_MODES.has(mode))).toEqual([]);
    }
    expect(identityPermissionModes("claude-native").map((mode) => mode.label)).toEqual([
      "Manual",
      "Plan",
      "Accept edits",
      "Auto",
    ]);
    expect(identityPermissionModes("cursor-native").map((mode) => mode.value)).toEqual([
      "ask",
      "plan",
      "auto-review",
    ]);
    expect(identityPermissionModes("devin-native").map((mode) => mode.value)).toEqual([
      "accept-edits",
      "smart",
    ]);
    expect(identityPermissionModes("antigravity-native")).toEqual([]);
    expect(identityPermissionModes("claude-sdk")).toEqual([]);
    expect(identityPermissionModes(null)).toEqual([]);
  });

  it("offers Pi's ask mode only once the server declares it", () => {
    expect(identityPermissionModes("pi-native")).toEqual([]);
    expect(identityPermissionModes("pi-native", { "claude-native": "default" })).toEqual([]);
    expect(identityPermissionModes("native-pi", { "pi-native": "ask" })).toEqual([
      { value: "ask", label: "Ask before Pi’s changes" },
    ]);
  });

  it("offers an ACP harness's asking modes only once the server declares them", () => {
    expect(identityPermissionModes("antigravity-acp")).toEqual([]);
    expect(
      identityPermissionModes("antigravity-acp", { "antigravity-acp": "default" }).map(
        (mode) => mode.value,
      ),
    ).toEqual(["default", "plan", "acceptEdits"]);
  });

  it("waits for the server's role modes before it refuses a Pi role or offers it a mode", async () => {
    let answerCatalog: () => void = () => {};
    const catalog = new Promise<Reply>((resolve) => {
      answerCatalog = () =>
        resolve([200, { object: "list", data: [], factory_role_modes: { "pi-native": "ask" } }]);
    });
    serve({
      owned: true,
      projectConfig: { agent_id: "ag_pi" },
      override: (_, path) =>
        path === "/v1/agents"
          ? [
              200,
              { data: [...AGENTS, { id: "ag_pi", name: "pi-native-ui", harness: "pi-native" }] },
            ]
          : path === "/v1/harnesses"
            ? catalog
            : undefined,
    });
    const settings = renderSettings(null, {});
    // Project default shows Pi's icon once the project and its agents have loaded.
    const agent = within(settings).getByRole("combobox", { name: "Agent" });
    await waitFor(() => expect(agent.querySelector('[data-harness-icon="pi"]')).not.toBeNull());
    expect(within(settings).getByRole("status")).toHaveTextContent(
      "Loading session defaults and agents…",
    );
    expect(within(settings).queryByRole("alert")).toBeNull();

    await act(async () => answerCatalog());
    expect(await optionsOf(settings, "Permission mode")).toEqual([
      "Project default (Ask before Pi’s changes)",
      "Ask before Pi’s changes",
    ]);
    expect(within(settings).queryByRole("alert")).toBeNull();
  });

  it.each(["modern", "legacy", "redacted"])(
    "keeps owner settings unchanged on a Manager save (response: %s)",
    async (representation) => {
      const legacyAgent = representation === "legacy";
      const redacted = representation === "redacted";
      const role = {
        ...PLACED,
        agent_id: redacted ? undefined : PLACED.agent_id,
        ...(redacted && { owner_set: ["agent_id", "permission_mode", "workspace"] }),
        session_overrides: {
          ...(redacted ? { model: "gpt-5" } : PLACED.session_overrides),
          ...(legacyAgent ? { agent_id: PLACED.agent_id } : {}),
        },
        ...(!legacyAgent && { saved_permission_mode: "approve-for-me" }),
        ...(redacted && {
          effective_harness: "codex-native",
          effective_permission_mode: "approve-for-me",
          available_permission_modes: ["read-only", "ask-for-approval", "approve-for-me"],
        }),
      };
      const recorded = serve({
        owned: false,
        creatorControls: false,
        level: MANAGER,
        identities: [LEAD, role],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      expect(
        recorded.find(
          (call) => call.method === "GET" && call.path.startsWith(`${PROJECT}/identities`),
        )?.path,
      ).toBe(`${PROJECT}/identities?limit=100&include_sessions=true`);
      if (legacyAgent) {
        expect(dialog).toHaveTextContent("Set by owner: Agent, Permission mode, Workspace.");
      } else {
        expect(dialog).toHaveTextContent("Set by owner: Agent, Workspace.");
        expect(dialog).toHaveTextContent("Saved: approve-for-me");
        expect(dialog).toHaveTextContent("The project owner can change this.");
      }
      if (redacted) {
        expect(dialog).not.toHaveTextContent("Harness:");
        expect(dialog).not.toHaveTextContent("Effective permission mode:");
        expect(within(dialog).getByText("Set for this role", { exact: true })).toBeInTheDocument();
        expect(dialog).toHaveTextContent(
          "Available modes: Read Only, Ask for approval, Approve for me",
        );
      }
      expect(dialog).not.toHaveTextContent("ag_codex");

      expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveValue("gpt-5");
      for (const label of ["Agent", "Permission mode"]) {
        expect(within(dialog).queryByRole("combobox", { name: label })).toBeNull();
      }
      for (const key of OWNER_ONLY_OVERRIDE_KEYS) {
        expect(dialog).not.toHaveTextContent(key);
      }
      expect(dialog).not.toHaveTextContent("/work/design");
      expect(recorded.some((call) => call.path.startsWith("/v1/agents"))).toBe(false);

      fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
        target: { value: "gpt-5.1" },
      });
      await pickOption(dialog, "Cost control", "Off");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(await within(dialog).findByText(SETTINGS_NOTE)).toBeInTheDocument();
      const [patch] = writes(recorded);
      expect(patch.path).toBe(`${PROJECT}/identities/${DESIGNER_ID}`);
      expect(JSON.parse(patch.body!)).toEqual({
        session_overrides: {
          ...(!redacted && { permission_mode: "approve-for-me", workspace: "/work/design" }),
          model: "gpt-5.1",
          cost_control: "off",
        },
      });
    },
  );

  it.each([true, false])(
    "preserves legacy-only agents and gates unsupported controls (owner: %s)",
    async (owned) => {
      const legacy = [
        LEAD,
        { ...DESIGNER, session_overrides: { agent_id: "ag_claude", model: "old-model" } },
      ].map(({ agent_id: _agent, reviewer: _reviewer, ...role }) => role);
      const recorded = serve({
        owned,
        level: MANAGER,
        identities: legacy,
        override: (method, path) =>
          method === "GET" && path === `${PROJECT}/identities`
            ? [
                200,
                {
                  object: "list",
                  data: legacy,
                  next_cursor: null,
                  router_identity_id: "orchestrator",
                },
              ]
            : undefined,
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      expect(within(dialog).queryByRole("combobox", { name: "Reviewer" })).toBeNull();
      expect(
        within(dialog).getByRole("combobox", { name: "Receives routed events" }),
      ).toBeInTheDocument();
      pick(dialog, "Designer");
      if (owned) expect(within(dialog).getByRole("combobox", { name: "Agent" })).toBeDisabled();
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
        target: { value: "new-model" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { agent_id: "ag_claude", model: "new-model" },
      });
      if (owned) {
        pick(dialog, "New team member");
        expect(within(dialog).getByRole("combobox", { name: "Agent" })).toBeDisabled();
      }
    },
  );

  it("treats a modern null agent as authoritative over a nested legacy alias", async () => {
    const recorded = serve({
      owned: true,
      identities: [
        LEAD,
        { ...DESIGNER, agent_id: null, session_overrides: { agent_id: "ag_claude" } },
      ],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Start session" })).not.toBeDisabled();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
      target: { value: "new-model" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      session_overrides: { model: "new-model" },
    });
  });

  const codexModes = ["Project default", "Read Only", "Ask for approval", "Approve for me"];

  it.each([
    { agentId: "ag_codex", selected: "Codex" },
    { agentId: null, selected: "Project default (Codex)" },
  ])(
    "warns when removing the harness makes the owner's permission mode incompatible ($selected)",
    async ({ agentId, selected }) => {
      const writer = identity({
        id: "writer",
        name: "Writer",
        agent_id: agentId,
        session_overrides: { harness: "claude-native", permission_mode: "plan" },
        saved_permission_mode: "plan",
        effective_harness: "claude-native",
        effective_permission_mode: "plan",
        available_permission_modes: ["plan", "acceptEdits"],
      });
      const recorded = serve({
        owned: true,
        identities: [LEAD, writer],
        projectConfig: { agent_id: "ag_codex" },
      });
      renderHome();
      const dialog = await openTeam({ unfold: false });
      pick(dialog, "Writer");
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent(selected);
      expect(within(dialog).getByText(/^Effective harness: Claude Code$/)).toBeInTheDocument();
      expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent("Plan");
      expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
        target: { value: "new-model" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await within(dialog).findByTestId("factory-team-saved");
      expect(writes(recorded)).toHaveLength(1);
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: {
          harness: "claude-native",
          permission_mode: "plan",
          model: "new-model",
        },
      });
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent(selected);
      expect(within(dialog).getByText(/^Effective harness: Claude Code$/)).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove harness" }));
      expect(within(dialog).getByRole("alert")).toHaveTextContent(
        "This permission mode is not offered for the selected harness",
      );
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent(selected);
      expect(within(dialog).getByText(/^Effective harness: Codex$/)).toBeInTheDocument();
      expect(
        within(dialog).getByRole("button", { name: "Remove permission_mode" }),
      ).toBeInTheDocument();
    },
  );

  const replaceUnavailableAgent = async (
    creatorControls: boolean | undefined,
    resetDefault = false,
  ) => {
    const cold = {
      ...REVIEWER,
      agent_id: "ag_missing",
      owner_set: ["permission_mode", "workspace"],
      session_overrides: { permission_mode: "plan" },
      saved_permission_mode: "plan",
      effective_harness: null,
      effective_permission_mode: null,
      available_permission_modes: [],
    };
    const resetRole = {
      ...cold,
      agent_id: "ag_role_copy",
      agent_is_role_copy: true,
      session_overrides: {},
      saved_permission_mode: null,
      effective_harness: "codex-native",
      effective_permission_mode: "read-only",
      available_permission_modes: ["read-only", "ask-for-approval", "approve-for-me"],
    };
    let resetSaved = false;
    const recorded = serve({
      owned: creatorControls === undefined,
      projectConfig: resetDefault ? { agent_id: "ag_codex" } : {},
      level: MANAGER,
      creatorControls,
      identities: [
        { ...LEAD, owner_set: ["workspace"] },
        resetDefault ? { ...resetRole, agent_id: "ag_codex", agent_is_role_copy: false } : cold,
      ],
      override: (method, path, body) => {
        if (resetDefault && method === "PATCH" && path === `${PROJECT}/identities/${REVIEWER_ID}`) {
          expect(body).toEqual({ agent_id: null });
          resetSaved = true;
          return [200, resetRole];
        }
        if (resetSaved && method === "GET" && path === `${PROJECT}/identities`)
          return [200, { data: [LEAD, resetRole], next_cursor: null }];
        return method === "GET" && path.endsWith("/placement")
          ? [
              200,
              {
                expected: {},
                unavailable: {},
                can_edit: ["placement", "agent"],
                choices: { placement: [], agent: [] },
              },
            ]
          : undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    if (resetDefault) {
      pick(dialog, "Reviewer");
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent("Codex");
      await pickOption(dialog, "Agent", "Project default (Codex)");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await within(dialog).findByTestId("factory-team-saved");
      const save = within(dialog).getByRole("button", { name: "Save" });
      await waitFor(() => expect(save).toBeDisabled());
      expect(await enabledSelect(dialog, "Agent")).toHaveTextContent("Project default (Codex)");
      expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveTextContent(
        "Project defaults",
      );
      fireEvent.submit(save.closest("form")!);
      expect(writes(recorded)).toHaveLength(1);
      return;
    }

    expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveTextContent(
      "Project defaults",
    );
    // The Lead runs the project's default agent, which the project doesn't set here.
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();

    pick(dialog, "Reviewer");
    expect(dialog).not.toHaveTextContent("Project defaults are hidden.");
    expect(dialog).not.toHaveTextContent("Set by owner:");
    if (creatorControls !== undefined)
      expect(
        await within(dialog).findByRole("region", { name: "Role placement" }),
      ).toBeInTheDocument();
    expect(recorded.some((call) => call.path.endsWith("/placement"))).toBe(
      creatorControls !== undefined,
    );
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "This permission mode is not offered for the selected harness",
    );
    await pickOption(dialog, "Agent", "Codex");
    expect(dialog).not.toHaveTextContent("Harness: Unavailable");
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toHaveTextContent(
      "Project default",
    );
    expect(await optionsOf(dialog, "Permission mode")).toEqual(codexModes);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    expect(
      within(dialog).queryByRole("button", { name: "Remove permission_mode" }),
    ).not.toBeInTheDocument();
    fireEvent.pointerDown(await enabledSelect(dialog, "Permission mode"), {
      button: 0,
      pointerType: "mouse",
    });
    const readOnlyOption = await screen.findByRole("option", { name: "Read Only" });
    expect(readOnlyOption.closest('[data-slot="select-viewport"]')).toHaveAttribute(
      "data-position",
      "popper",
    );
    expect(screen.getByRole("listbox")).toHaveAttribute("data-side", "bottom");
    fireEvent.click(readOnlyOption);
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      agent_id: "ag_codex",
      session_overrides: { permission_mode: "read-only" },
    });
    await within(dialog).findByTestId("factory-team-saved");
  };
  it.each([
    { creatorControls: undefined, resetDefault: false },
    { creatorControls: true, resetDefault: false },
    { creatorControls: true, resetDefault: true },
  ])(
    "saves an owner or Manager's agent choice (creator $creatorControls, reset $resetDefault)",
    ({ creatorControls, resetDefault }) => replaceUnavailableAgent(creatorControls, resetDefault),
  );

  it("offers Claude modes up to Auto and lets the owner restore the project default", async () => {
    const codex = {
      ...PLACED,
      saved_permission_mode: "approve-for-me",
      effective_harness: "codex-native",
      effective_permission_mode: "approve-for-me",
      available_permission_modes: ["read-only", "ask-for-approval", "approve-for-me"],
    };
    const recorded = serve({ owned: true, identities: [LEAD, codex] });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    pick(dialog, "Designer");
    expect(dialog).not.toHaveTextContent("Harness:");
    expect(await optionsOf(dialog, "Permission mode")).toEqual(codexModes);
    expect(within(dialog).getByText(/workspace: "\/work\/design"/)).toBeInTheDocument();

    await pickOption(dialog, "Permission mode", "Read Only");
    const permissionRow = within(dialog)
      .getByRole("combobox", { name: "Permission mode" })
      .closest("label")!;
    expect(permissionRow).not.toHaveTextContent("Set for this role");
    expect(permissionRow.querySelectorAll(":scope > span")).toHaveLength(1);

    // Changing harness clears the role’s model and permission overrides.
    await pickOption(dialog, "Agent", "Claude Code");
    expect(dialog).not.toHaveTextContent("Harness: codex-native");
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toHaveTextContent(
      "Project default",
    );
    expect(await optionsOf(dialog, "Permission mode")).toEqual([
      "Project default",
      "Manual",
      "Plan",
      "Accept edits",
      "Auto",
    ]);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    expect(
      within(dialog).queryByRole("button", { name: "Remove permission_mode" }),
    ).not.toBeInTheDocument();
    await pickOption(dialog, "Permission mode", "Auto");
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove workspace" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      agent_id: "ag_claude",
      session_overrides: { permission_mode: "auto" },
    });
    await waitFor(() =>
      expect(within(dialog).getByRole("combobox", { name: "Agent" })).toBeEnabled(),
    );
    await pickOption(dialog, "Agent", "Project default");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(2));
    expect(JSON.parse(writes(recorded)[1].body!)).toMatchObject({ agent_id: null });
    await within(dialog).findByTestId("factory-team-saved");
  });

  it.each(
    [undefined, true].flatMap((creatorControls) => [
      {
        setting: "Cost control",
        role: "Planner",
        settings: { cost_control: "off" },
        creatorControls,
      },
      {
        setting: "Model",
        role: "Editor",
        settings: { cost_control: "on", model: "new-model" },
        creatorControls,
      },
    ]),
  )(
    "offers Codex modes after changing $setting under Smart Routing (creator controls $creatorControls)",
    async ({ setting, role, settings, creatorControls }) => {
      const routed = identity({
        agent_id: "ag_codex",
        session_overrides: { cost_control: "on", permission_mode: "plan" },
        saved_permission_mode: "plan",
        effective_harness: null,
        effective_permission_mode: null,
        available_permission_modes: [],
      });
      const recorded = serve({
        owned: creatorControls === undefined,
        creatorControls,
        level: MANAGER,
        identities: [
          LEAD,
          { ...routed, id: "planner", name: "Planner" },
          { ...routed, id: "editor", name: "Editor" },
        ],
      });
      renderHome();
      const dialog = await openTeam({ unfold: false });

      pick(dialog, role);
      await enabledSelect(dialog, "Agent");
      expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();
      if (setting === "Cost control") {
        await pickOption(dialog, "Cost control", "Off");
      } else {
        fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
          target: { value: "new-model" },
        });
      }

      expect(await enabledSelect(dialog, "Permission mode")).toBeEnabled();
      expect(dialog).toHaveTextContent('permission_mode: "plan"');
      expect(dialog).not.toHaveTextContent("Effective permission mode: Unavailable");
      expect(await optionsOf(dialog, "Permission mode")).toEqual(codexModes);
      await pickOption(dialog, "Permission mode", "Read Only");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await within(dialog).findByTestId("factory-team-saved");
      expect(writes(recorded)).toHaveLength(1);
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { ...settings, permission_mode: "read-only" },
      });
    },
  );

  describe("owner permission mode choices", () => {
    const incompatible = {
      ...DESIGNER,
      agent_id: "ag_claude",
      session_overrides: { permission_mode: "read-only", workspace: "/work/design" },
      saved_permission_mode: "read-only",
      effective_harness: "claude-native",
      effective_permission_mode: null,
      available_permission_modes: ["plan", "acceptEdits"],
    };
    const unreadable = {
      ...REVIEWER,
      agent_id: "ag_missing",
      session_overrides: { permission_mode: "plan" },
      saved_permission_mode: "plan",
      effective_harness: null,
      effective_permission_mode: null,
      available_permission_modes: [],
    };
    const cold = {
      ...LEAD,
      agent_id: "ag_codex",
      session_overrides: { permission_mode: "read-only" },
      saved_permission_mode: "read-only",
      effective_harness: null,
      effective_permission_mode: null,
      available_permission_modes: ["read-only", "approve-for-me"],
    };
    const unknown = identity({
      id: "writer",
      name: "Writer",
      agent_id: "ag_custom",
      session_overrides: { permission_mode: "plan" },
      saved_permission_mode: "plan",
      effective_harness: null,
      effective_permission_mode: null,
      available_permission_modes: ["plan", "read-only"],
    });
    function servePermissionModes() {
      return serve({
        owned: true,
        identities: [cold, incompatible, unreadable, unknown],
        override: (_method, path, _body, _headers, search) => {
          if (path === "/v1/agents" && !search.has("scope")) {
            return [
              200,
              {
                object: "list",
                data: [
                  ...AGENTS,
                  {
                    ...AGENTS[1],
                    id: "ag_custom",
                    name: "custom-agent",
                    display_name: "Custom agent",
                    harness: null,
                    builtin: false,
                  },
                ],
                next_cursor: null,
              },
            ];
          }
          return undefined;
        },
      });
    }

    it("offers compatible modes and resets to inherit without dropping other overrides", async () => {
      const recorded = servePermissionModes();
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      expect(within(dialog).getByText(/This permission mode is not offered/)).toBeInTheDocument();
      expect(await optionsOf(dialog, "Permission mode")).toEqual([
        "Project default",
        "Plan",
        "Accept edits",
      ]);
      expect(recorded.some((call) => call.path === "/v1/agents")).toBe(true);
      await pickOption(dialog, "Permission mode", "Accept edits");
      expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { permission_mode: "acceptEdits", workspace: "/work/design" },
      });
      await within(dialog).findByTestId("factory-team-saved");

      await pickOption(dialog, "Permission mode", "Project default");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(2));
      expect(JSON.parse(writes(recorded)[1].body!)).toEqual({
        session_overrides: { workspace: "/work/design" },
      });
      await within(dialog).findByTestId("factory-team-saved");
    });

    it("offers the Lead its harness modes before that harness is known", async () => {
      const recorded = servePermissionModes();
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Lead");
      const permissionPicker = await enabledSelect(dialog, "Permission mode");
      expect(permissionPicker).toHaveTextContent("Read Only");
      expect(
        within(dialog).queryByRole("button", { name: "Remove permission_mode" }),
      ).not.toBeInTheDocument();
      expect(await optionsOf(dialog, "Permission mode")).toEqual([
        "Project default",
        "Read Only",
        "Approve for me",
      ]);
      await pickOption(dialog, "Permission mode", "Approve for me");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { permission_mode: "approve-for-me" },
      });
      await within(dialog).findByTestId("factory-team-saved");
    });

    it("removes stored modes when the agent is unreadable or its harness is unknown", async () => {
      const recorded = servePermissionModes();
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Reviewer");
      expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();
      fireEvent.click(
        await within(dialog).findByRole("button", { name: "Remove permission_mode" }),
      );
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({ session_overrides: {} });
      await within(dialog).findByTestId("factory-team-saved");

      pick(dialog, "Writer");
      await enabledSelect(dialog, "Agent");
      expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove permission_mode" }));
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(2));
      expect(JSON.parse(writes(recorded)[1].body!)).toEqual({ session_overrides: {} });
    });
  });

  it("never offers a stored mode that skips approval, even one an older server kept", async () => {
    const stored = { permission_mode: "bypassPermissions" };
    const recorded = serve({
      owned: true,
      identities: [LEAD, { ...DESIGNER, agent_id: "ag_claude", session_overrides: stored }],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    expect(await optionsOf(dialog, "Permission mode")).toEqual([
      "Project default",
      "Manual",
      "Plan",
      "Accept edits",
      "Auto",
    ]);
    const model = within(dialog).getByRole("textbox", { name: "Model" });
    fireEvent.change(model, { target: { value: " model name " } });
    expect(model).toHaveValue(" model name ");
    fireEvent.blur(model);
    expect(model).toHaveValue("model name");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(writes(recorded)).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove permission_mode" }));
    fireEvent.change(model, { target: { value: " keyboard submission " } });
    fireEvent.submit(within(dialog).getByRole("button", { name: "Save" }).closest("form")!);
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      session_overrides: { model: "keyboard submission" },
    });
  });

  const blockUnsafeOverlay = async (creatorControls: boolean) => {
    const recorded = serve({
      owned: false,
      creatorControls,
      level: MANAGER,
      identities: [
        LEAD,
        { ...DESIGNER, session_overrides: { permission_mode: "bypassPermissions" } },
      ],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    expect(
      within(dialog).getByText(
        creatorControls
          ? /^Choose a supported permission mode before saving session settings/
          : /Ask the project owner to choose a supported permission mode/,
      ),
    ).toBeInTheDocument();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Updated instructions" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      instructions: "Updated instructions",
    });
    await within(dialog).findByTestId("factory-team-saved");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
      target: { value: "high" },
    });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(writes(recorded)).toHaveLength(1);
    fireEvent.click(within(dialog).getByRole("button", { name: /^Agent & model/ }));
    expect(dialog).toHaveTextContent(
      creatorControls
        ? "Choose a supported permission mode under Agent & model to save these settings."
        : "Ask the project owner to choose a supported permission mode before saving these settings.",
    );
  };
  it.each([false, true])(
    "keeps unsafe overlays blocked for a Manager (creator controls %s)",
    blockUnsafeOverlay,
  );

  it("uses the inherited project harness for modes even when the role chooses another agent", async () => {
    serve({
      owned: true,
      projectConfig: { harness: "codex-native" },
    });
    const dialog = renderSettings("ag_claude", {});
    await waitFor(() =>
      expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).not.toBeDisabled(),
    );
    expect(await optionsOf(dialog, "Permission mode")).toEqual([
      "Project default",
      "Read Only",
      "Ask for approval",
      "Approve for me",
    ]);
  });

  it.each([
    ["own agent", "ag_claude", {}, "Project default"],
    ["same harness", null, { harness: "claude-native" }, "Project default"],
    ["project settings", null, {}, "Project default (Plan)"],
    ["own mode", null, { permission_mode: "acceptEdits" }, "Accept edits"],
  ] as const)("shows the mode for %s", async (_, agentId, overrides, label) => {
    serve({ owned: true, projectConfig: { harness: "claude-native", permission_mode: "plan" } });
    const dialog = renderSettings(agentId, overrides);
    expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(label);
  });

  it.each([
    { projectMode: "acceptEdits", label: "Project default (Accept edits)" },
    { projectMode: "read-only", label: "Project default" },
  ])(
    "keeps a blank mode when selecting Project default ($projectMode)",
    async ({ projectMode, label }) => {
      const recorded = serve({
        owned: true,
        projectConfig: {
          agent_id: "ag_claude",
          harness: "claude-native",
          permission_mode: projectMode,
        },
        identities: [LEAD, { ...DESIGNER, agent_id: "ag_claude", session_overrides: {} }],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      await pickOption(dialog, "Agent", "Project default (Claude Code)");
      expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(label);
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        agent_id: null,
      });
      if (projectMode === "acceptEdits") {
        await within(dialog).findByTestId("factory-team-saved");
        await pickOption(dialog, "Permission mode", "Plan");
        await pickOption(dialog, "Agent", "Claude Code");
        await pickOption(dialog, "Agent", "Project default (Claude Code)");
        expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(/^Plan$/);
        fireEvent.click(within(dialog).getByRole("button", { name: /^Save$/ }));
        await waitFor(() => expect(writes(recorded)).toHaveLength(2));
        expect(JSON.parse(writes(recorded)[1].body!)).toEqual({
          session_overrides: { permission_mode: "plan" },
        });
      }
    },
  );

  it.each([
    { projectConfig: {}, from: "ag_codex", label: "Claude Code", mode: undefined },
    {
      projectConfig: { harness: "claude-native" },
      from: "ag_codex",
      label: "Claude Code",
      mode: undefined,
    },
    { projectConfig: {}, from: "ag_claude", label: "Cursor", mode: "ask" },
    { projectConfig: {}, from: "ag_claude", label: "Devin", mode: "accept-edits" },
    { projectConfig: {}, from: "ag_claude", label: "Codex", mode: undefined },
    {
      projectConfig: {
        agent_id: "ag_cursor",
        harness: "cursor-native",
        permission_mode: "auto-review",
      },
      from: "ag_codex",
      overrides: { harness: "codex-native" },
      label: "Project default (Cursor)",
      mode: undefined,
    },
  ])(
    "resets or preserves dependent settings when picking $label ($projectConfig)",
    async ({ projectConfig, from, overrides, label, mode }) => {
      serve({ owned: true, projectConfig });
      const dialog = renderSettings(from, {
        ...overrides,
        model: "saved-model",
        effort: "high",
        permission_mode: "plan",
      });
      await pickOption(dialog, "Agent", label);
      const sameHarness = projectConfig.harness === "claude-native";
      expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(
        sameHarness
          ? "Plan"
          : mode === "ask"
            ? "Ask"
            : mode === "accept-edits"
              ? "Accept edits"
              : "Project default",
      );
      expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveValue(
        sameHarness ? "saved-model" : "",
      );
      expect(within(dialog).getByRole("textbox", { name: "Effort" })).toHaveValue(
        sameHarness ? "high" : "",
      );
      expect(dialog.changed).toHaveBeenLastCalledWith(
        sameHarness
          ? { model: "saved-model", effort: "high", permission_mode: "plan" }
          : mode
            ? { permission_mode: mode }
            : {},
      );
    },
  );

  it.each([
    {
      agent: "ag_cursor",
      harness: "cursor-native",
      projectMode: "plan",
      label: "Cursor",
      mode: "ask",
    },
    {
      agent: "ag_devin",
      harness: "devin-native",
      projectMode: "smart",
      label: "Devin",
      mode: "accept-edits",
    },
  ])(
    "gives a role its own $label agent a mode over the same project harness",
    async ({ agent, harness, projectMode, label, mode }) => {
      serve({
        owned: true,
        projectConfig: { agent_id: agent, harness, permission_mode: projectMode },
      });
      const dialog = renderSettings(null, { model: "saved-model", effort: "high" });
      await pickOption(dialog, "Agent", label);
      // An own agent stops the project's mode from reaching the role, and these harnesses need one.
      expect(dialog.changed).toHaveBeenLastCalledWith({
        model: "saved-model",
        effort: "high",
        permission_mode: mode,
      });
      expect(within(dialog).queryByText(/Choose a permission mode/)).toBeNull();
    },
  );

  it("keeps session settings read-only while discovery is incomplete", async () => {
    serve({
      owned: true,
      override: (_, path) => (path === "/v1/agents" ? new Promise<Reply>(() => {}) : undefined),
    });
    const dialog = renderSettings(PLACED.agent_id, PLACED.session_overrides);
    expect(within(dialog).getByRole("combobox", { name: "Agent" })).toBeDisabled();
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toBeDisabled();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  it("displays a stored Codex default as approve for me without rewriting it", async () => {
    const recorded = serve({
      owned: true,
      identities: [
        LEAD,
        {
          ...PLACED,
          session_overrides: { ...PLACED.session_overrides, permission_mode: "default" },
        },
      ],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    await waitFor(() =>
      expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).not.toBeDisabled(),
    );
    expect(within(dialog).getByRole("combobox", { name: "Permission mode" })).toHaveTextContent(
      "Approve for me",
    );
    expect(within(dialog).queryByRole("alert")).toBeNull();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
      target: { value: "other-model" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!).session_overrides.permission_mode).toBe("default");
  });

  it.each([
    { label: "empty", effort: "" },
    { label: "permitted", effort: "high" },
  ])("creates a Manager's role with $label overrides", async ({ effort }) => {
    const recorded = serve({ owned: false, level: MANAGER });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "New team member");
    expect(within(dialog).queryByRole("combobox", { name: "Permission mode" })).toBeNull();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "  PM " },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
      target: { value: effort },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add member" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(writes(recorded)[0].path).toBe(`${PROJECT}/identities`);
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      name: "PM",
      instructions: "",
      ...(effort && { session_overrides: { effort } }),
    });
    expect(await within(dialog).findByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("PM");
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });
});

describe("the Factory Team", () => {
  it("doesn't show Team or request identities when the server reports Factory off", async () => {
    const recorded = serve({
      owned: true,
      optedIn: false,
      projectConfig: { factory: { enabled: true } },
    });
    renderHome();
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    await waitFor(() =>
      expect(recorded.some((call) => call.path === `${PROJECT}/factory`)).toBe(true),
    );
    expect(screen.queryByRole("tab", { name: "Team" })).not.toBeInTheDocument();
    expect(recorded.filter((call) => /\/identities/.test(call.path))).toEqual([]);
  });

  it.each([
    { label: "Viewer", level: VIEWER },
    { label: "Editor", level: EDITOR },
  ])("is read-only for a $label", async ({ level }) => {
    const recorded = serve({ owned: false, level, identities: [LEAD, REVIEWER, PLACED] });
    renderHome();
    const dialog = await openTeam();

    // The mandate has its own dialog, from the project's menu.
    expect(
      within(within(dialog).getByRole("navigation")).queryByRole("button", { name: "Mandate" }),
    ).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /New team member/ })).toBeNull();

    for (const name of ["Lead", "Reviewer", "Designer"]) {
      pick(dialog, name);
      expect(within(dialog).getByRole("textbox", { name: fieldFor(name) })).toHaveAttribute(
        "readonly",
      );
      for (const action of [/^Save$/, /session/, /Retire/, /Delete/, /Restore/]) {
        expect(within(dialog).queryByRole("button", { name: action })).toBeNull();
      }
    }
    expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveAttribute("readonly");
    expect(within(dialog).getByRole("combobox", { name: "Cost control" })).toBeDisabled();
    expect(within(dialog).queryByRole("combobox", { name: "Permission mode" })).toBeNull();
    expect(dialog).not.toHaveTextContent("/work/design");
    expect(within(dialog).queryByRole("combobox", { name: "Agent" })).toBeNull();
    expect(writes(recorded)).toEqual([]);
  });

  // Guard lazy choices and stale-save recovery through the real Team controls.
  it.each([
    ["stale reload", 200],
    ["paged choices and save", 200],
    ["paged choices and stale reload", 403],
    ["paged choices and stale reload", 404],
  ] as const)(
    "repairs placement with %s, server status %s",
    async (placementScenario, serverStatus) => {
      const pagingOnly = placementScenario === "paged choices and save";
      const identityId = serverStatus === 200 ? "orchestrator" : REVIEWER_ID;
      const path = `${PROJECT}/factory/identities/${identityId}/placement`;
      const expected = {
        host_id: "lost",
        workspace: "/old",
        use_worktree: null,
        base_branch: null,
        agent_id: null,
      };
      const current = { ...expected, workspace: "/new" };
      let stale = !pagingOnly;
      let saved = false;
      let loadFailed = pagingOnly;
      let reloadFailed = pagingOnly;
      let permissionRejected = false;
      const permissionError =
        "Choose one of this project's agents or a server agent; only the owner chooses one of their personal agents";
      const savedValues = {
        ...expected,
        host_id: "source-host",
        workspace: "/source",
        use_worktree: false,
        agent_id: "later-agent",
      };
      const view = {
        host_name: null,
        host_id: "lost",
        workspace: "/old",
        use_worktree: null,
        base_branch: null,
        agent_name: serverStatus === 200 ? "claude-native-ui" : "custom_agent",
        agent_next_after: "page-one",
        identity_next_after: "role-page-one",
        expected,
        unavailable: { host: "The owner's host is unavailable. Ask the owner to change it." },
        can_edit: ["placement", "agent"],
        choices: {
          placement: [
            {
              choice: { from: "project" },
              label: "Use the project's settings",
              host_name: "Project computer",
              workspace: "/project",
              online: false,
            },
          ],
          agent: [
            {
              choice: { from: "project" },
              label: "claude-native-ui (fork first) (switch second)",
            },
          ],
        },
      };
      const recorded = serve({
        owned: false,
        level: MANAGER,
        override(method, url, body, _headers, search) {
          if (url !== path) return;
          if (method === "GET") {
            if (serverStatus === 404) return [404, { detail: "Not Found" }];
            if (serverStatus === 200 && !loadFailed) {
              loadFailed = true;
              return [503, { detail: "Temporary failure" }];
            }
            if (serverStatus === 200 && !stale && !reloadFailed) {
              reloadFailed = true;
              return [503, { detail: "Temporary reload failure" }];
            }
            if (saved)
              return [
                200,
                {
                  ...view,
                  ...savedValues,
                  host_name: "Source computer",
                  agent_name: "Later agent",
                  expected: savedValues,
                  unavailable: {},
                },
              ];
            if (search.has("identity_after")) {
              expect(search.get("identity_after")).toBe("role-page-one");
              return [
                200,
                {
                  ...view,
                  identity_next_after: null,
                  choices: {
                    placement: [
                      {
                        choice: { from: "identity", identity_id: "source-role" },
                        label: "Same as Engineer",
                        host_name: "Source computer",
                        workspace: "/source",
                        online: true,
                      },
                    ],
                    agent: [
                      {
                        choice: { from: "identity", identity_id: "source-role" },
                        label: "The Engineer's agent",
                      },
                    ],
                  },
                },
              ];
            }
            if (search.has("agent_after")) {
              expect(search.get("agent_after")).toBe("page-one");
              if (serverStatus === 403) return [403, { detail: "Forbidden" }];
              return [
                200,
                {
                  ...view,
                  agent_next_after: null,
                  choices: {
                    ...view.choices,
                    agent: [
                      { choice: { from: "server", agent_id: "later-agent" }, label: "Later agent" },
                    ],
                  },
                },
              ];
            }
            return [
              200,
              stale ? view : { ...view, workspace: current.workspace, expected: current },
            ];
          }
          if (method === "PUT") {
            expect(body).toEqual({
              placement:
                stale || !pagingOnly
                  ? { from: "project" }
                  : { from: "identity", identity_id: "source-role" },
              ...(!stale && pagingOnly && { agent: { from: "server", agent_id: "later-agent" } }),
              expected: stale ? expected : current,
            });
            if (stale) return [409, { current }];
            if (pagingOnly && !permissionRejected) {
              permissionRejected = true;
              return [422, { detail: permissionError }];
            }
            saved = true;
            return [200, savedValues];
          }
          return undefined;
        },
      });
      renderHome();
      const dialog = await openTeam({ unfold: false });
      expect(recorded.some((call) => call.path.endsWith("/placement"))).toBe(false);
      pick(dialog, serverStatus === 200 ? "Lead" : "Reviewer");
      if (serverStatus === 404) {
        expect(
          await within(dialog).findByText(/This server doesn't support role placement editing yet/),
        ).toBeInTheDocument();
        expect(
          within(dialog).queryByRole("button", { name: "Save placement and agent" }),
        ).toBeNull();
        return;
      }
      if (serverStatus === 200 && !pagingOnly) {
        expect(await within(dialog).findByText("Couldn't load placement.")).toBeInTheDocument();
        fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
      }
      expect(await within(dialog).findByText(view.unavailable.host)).toBeInTheDocument();
      const placement = within(dialog).getByRole("region", { name: "Role placement" });
      const agentField = within(placement)
        .getByText(serverStatus === 200 ? "Claude Code" : "custom_agent", { selector: "dd span" })
        .closest("dd")!;
      expect(agentField.querySelector("[data-harness-icon='claude']") !== null).toBe(
        serverStatus === 200,
      );
      expect(agentField).not.toHaveTextContent("claude-native-ui");
      if (!pagingOnly) {
        fireEvent.pointerDown(await enabledSelect(placement, "Role agent"), {
          button: 0,
          pointerType: "mouse",
        });
        const builtinOption = await screen.findByRole("option", { name: "Claude Code" });
        expect(builtinOption.closest('[data-slot="select-viewport"]')).toHaveAttribute(
          "data-position",
          "popper",
        );
        expect(screen.getByRole("listbox")).toHaveAttribute("data-side", "bottom");
        expect(builtinOption.querySelector("[data-harness-icon='claude']")).not.toBeNull();
        expect(builtinOption).not.toHaveTextContent("fork");
        fireEvent.keyDown(builtinOption, { key: "Escape" });
        const select = await within(placement).findByRole("combobox", { name: "Role placement" });
        expect(
          within(select).getByRole("option", { name: /Project computer.*offline/ }),
        ).toBeInTheDocument();
        fireEvent.change(select, { target: { value: "0" } });
        const start =
          serverStatus === 200
            ? within(dialog).getByRole("button", { name: "Start session" })
            : null;
        if (start) expect(start).toBeDisabled();
        fireEvent.click(
          within(placement).getByRole("button", { name: "Save placement and agent" }),
        );
        expect(
          await within(placement).findByText(/Reload the current values before saving again/),
        ).toBeInTheDocument();
        expect(
          within(placement).getByRole("button", { name: "Save placement and agent" }),
        ).toBeDisabled();
        stale = false;
        fireEvent.click(within(placement).getByRole("button", { name: "Reload role placement" }));
        if (start) {
          await within(placement).findByText("Couldn't load placement.");
          expect(select).toBeInTheDocument();
          expect(select).toHaveValue("0");
          expect(start).toBeDisabled();
          expect(
            within(placement).getByRole("button", { name: "Reload role placement" }),
          ).toBeInTheDocument();
          fireEvent.click(within(placement).getByRole("button", { name: "Retry" }));
          expect(start).toBeDisabled();
        }
        await waitFor(() =>
          expect(
            within(placement).queryByRole("button", { name: "Reload role placement" }),
          ).toBeNull(),
        );
        if (start) {
          expect(within(placement).queryByText("Couldn't load placement.")).toBeNull();
          await waitFor(() => expect(start).toBeEnabled());
        }
      }
      expect(within(placement).getByText("/new")).toBeInTheDocument();
      expect(await optionsOf(placement, "Role agent")).not.toContain("Later agent");
      if (serverStatus === 200 && !pagingOnly) {
        fireEvent.change(within(placement).getByRole("combobox", { name: "Role placement" }), {
          target: { value: "0" },
        });
        fireEvent.click(
          within(placement).getByRole("button", { name: "Save placement and agent" }),
        );
        expect(
          await within(dialog).findByText(/new placement and agent apply at the next start/),
        ).toBeInTheDocument();
        return;
      }
      fireEvent.click(within(placement).getByRole("button", { name: "Load more agents" }));
      if (serverStatus === 403) {
        expect(
          await within(dialog).findByText(/Manager access is required to change this role/),
        ).toBeInTheDocument();
        expect(within(dialog).queryByRole("combobox", { name: "Role agent" })).toBeNull();
        expect(
          within(dialog).queryByRole("button", { name: "Save placement and agent" }),
        ).toBeNull();
        return;
      }
      await waitFor(() =>
        expect(within(placement).queryByRole("button", { name: "Load more agents" })).toBeNull(),
      );
      expect(await optionsOf(placement, "Role agent")).toContain("Later agent");
      expect(within(placement).queryByRole("button", { name: "Load more agents" })).toBeNull();
      fireEvent.click(within(placement).getByRole("button", { name: "Load more role choices" }));
      expect(
        await within(placement).findByRole("option", { name: /Same as Engineer/ }),
      ).toBeInTheDocument();
      expect(await optionsOf(placement, "Role agent")).toContain("The Engineer's agent");
      expect(
        within(placement).queryByRole("button", { name: "Load more role choices" }),
      ).toBeNull();
      await pickOption(placement, "Role agent", "Later agent");
      expect(within(placement).getByRole("combobox", { name: "Role agent" })).toHaveTextContent(
        "Later agent",
      );
      fireEvent.change(within(placement).getByRole("combobox", { name: "Role placement" }), {
        target: { value: "1" },
      });
      fireEvent.click(within(placement).getByRole("button", { name: "Save placement and agent" }));
      expect(await within(placement).findByText(permissionError)).toBeInTheDocument();
      expect(within(placement).getByRole("combobox", { name: "Role placement" })).toBeEnabled();
      expect(within(placement).getByRole("combobox", { name: "Role agent" })).toBeEnabled();
      expect(
        within(placement).getByRole("button", { name: "Save placement and agent" }),
      ).toBeEnabled();
      expect(within(placement).queryByRole("button", { name: "Reload role placement" })).toBeNull();
      expect(
        within(placement).queryByText(/Reload the current values before saving again/),
      ).toBeNull();
      fireEvent.click(within(placement).getByRole("button", { name: "Save placement and agent" }));
      expect(
        await within(dialog).findByText(/new placement and agent apply at the next start/),
      ).toBeInTheDocument();
      expect(within(placement).getByText("Source computer")).toBeInTheDocument();
      expect(within(placement).getByText("/source")).toBeInTheDocument();
      expect(
        within(placement).getByText("Later agent", { selector: "dd span" }),
      ).toBeInTheDocument();
    },
  );

  it("lets a Manager edit protected roles while owner settings stay hidden", async () => {
    const recorded = serve({
      owned: false,
      level: MANAGER,
      identities: [LEAD, REVIEWER, DESIGNER].map((role) => ({
        ...role,
        session_overrides: { harness: "codex-native" },
        owner_set: ["harness"],
      })),
    });
    renderHome();
    const dialog = await openTeam();

    for (const name of ["Lead", "Reviewer", "Designer"]) {
      pick(dialog, name);
      expect(within(dialog).getByRole("textbox", { name: fieldFor(name) })).not.toHaveAttribute(
        "readonly",
      );
      expect(within(dialog).getByRole("button", { name: /^Save$/ })).toBeInTheDocument();
      expect(within(dialog).queryByRole("combobox", { name: "Agent" })).toBeNull();
      expect(within(dialog).queryByRole("button", { name: "Remove harness" })).toBeNull();
    }
    pick(dialog, "Designer");
    expect(within(dialog).getByRole("button", { name: "Retire" })).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Delete" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: /session/ })).toBeNull();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Own the layouts and the copy." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByText(SNAPSHOT_NOTE)).toBeInTheDocument();

    expect(writes(recorded)).toEqual([
      {
        method: "PATCH",
        path: `${PROJECT}/identities/${DESIGNER_ID}`,
        body: JSON.stringify({ instructions: "Own the layouts and the copy." }),
      },
    ]);
  });

  it.each(["instructions", "placement", "agent"])(
    "requires saving role edits before a session can be launched: %s",
    async (field) => {
      let refreshed = false;
      let finishWrite = () => {};
      const pendingWrite = new Promise<void>((resolve) => {
        finishWrite = resolve;
      });
      const expected = {
        host_id: null,
        workspace: null,
        use_worktree: null,
        base_branch: null,
        agent_id: null,
      };
      const path = `${PROJECT}/factory/identities/orchestrator/placement`;
      const recorded = serve({
        owned: field === "instructions",
        level: MANAGER,
        override: async (method, url) => {
          if (url !== path) return;
          if (method === "PUT") {
            await pendingWrite;
            return [200, expected];
          }
          return [
            200,
            {
              ...expected,
              workspace: refreshed ? "/changed-remotely" : null,
              expected: refreshed ? { ...expected, workspace: "/changed-remotely" } : expected,
              agent_name: "Project agent",
              agent_next_after: null,
              identity_next_after: null,
              unavailable: {},
              can_edit: ["placement", "agent"],
              choices: {
                placement: [{ choice: { from: "project" }, label: "Use the project's settings" }],
                agent: [{ choice: { from: "project" }, label: "Project agent" }],
              },
            },
          ];
        },
      });
      const client = renderHome();
      const dialog = await openTeam();
      if (field === "instructions") {
        fireEvent.change(within(dialog).getByRole("textbox", { name: "Charter" }), {
          target: { value: "New instructions" },
        });
      } else if (field === "agent") {
        await within(dialog).findByRole("combobox", { name: "Role agent" });
        await pickOption(dialog, "Role agent", "Project agent");
      } else {
        fireEvent.change(
          await within(dialog).findByRole("combobox", {
            name: field === "agent" ? "Role agent" : "Role placement",
          }),
          { target: { value: "0" } },
        );
      }
      const start = within(dialog).getByRole("button", { name: "Start session" });
      expect(start).toBeDisabled();
      fireEvent.click(start);
      expect(writes(recorded)).toEqual([]);
      if (field === "instructions") return;
      refreshed = true;
      await act(async () => {
        await client.refetchQueries({
          queryKey: ["factory", PROJECT_ID, "identity-placement", "orchestrator"],
        });
      });
      await within(dialog).findByText("/changed-remotely");
      if (field === "agent") {
        expect(within(dialog).getByRole("combobox", { name: "Role agent" })).toHaveTextContent(
          "Project agent",
        );
      } else {
        expect(within(dialog).getByRole("combobox", { name: "Role placement" })).toHaveValue("0");
      }
      expect(start).toBeDisabled();
      fireEvent.click(within(dialog).getByRole("button", { name: /Agent & model/ }));
      expect(start).toBeDisabled();
      expect(
        within(dialog).getByText("Save changes before opening or starting this session."),
      ).toBeInTheDocument();
      fireEvent.click(start);
      expect(writes(recorded)).toEqual([]);
      fireEvent.click(within(dialog).getByRole("button", { name: /Agent & model/ }));
      if (field === "agent") {
        expect(
          await within(dialog).findByRole("combobox", { name: "Role agent" }),
        ).toHaveTextContent("Project agent");
      } else {
        expect(await within(dialog).findByRole("combobox", { name: "Role placement" })).toHaveValue(
          "0",
        );
      }
      expect(start).toBeDisabled();
      fireEvent.click(within(dialog).getByRole("button", { name: "Save placement and agent" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toMatchObject({ expected });
      expect(start).toBeDisabled();
      fireEvent.click(within(dialog).getByRole("button", { name: /Agent & model/ }));
      expect(start).toBeDisabled();
      fireEvent.click(start);
      expect(writes(recorded).some((call) => call.method === "POST")).toBe(false);
      await act(async () => finishWrite());
      await waitFor(() => expect(start).toBeEnabled());
    },
  );

  it("retries an initial team load failure", async () => {
    let failed = true;
    serve({
      owned: true,
      override: (method, path) =>
        failed && method === "GET" && path === `${PROJECT}/identities`
          ? [503, { error: { message: "Temporary failure" } }]
          : undefined,
    });
    renderHome();
    fireEvent.click(await screen.findByRole("tab", { name: "Team" }));
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    await within(panel).findByText("Couldn’t load this project’s team.");
    expect(within(panel).queryByRole("list", { name: "Team members" })).toBeNull();
    // On an older server, Edit team opens the dialog before the roster loads, so it fails too.
    fireEvent.click(within(panel).getByRole("button", { name: "Edit team" }));
    const dialog = await screen.findByTestId("factory-team-dialog");
    await within(dialog).findByText("Couldn’t load this project’s team.");
    expect(within(dialog).queryByRole("navigation", { name: "Team" })).toBeNull();
    failed = false;
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    await within(dialog).findByRole("navigation", { name: "Team" });
    expect(within(dialog).queryByRole("alert")).toBeNull();
    // The dialog's shared roster also recovers the compact panel behind it.
    fireEvent.keyDown(dialog, { key: "Escape" });
    await within(panel).findByRole("list", { name: "Team members" });
    expect(within(panel).queryByRole("alert")).toBeNull();
  });

  it("keeps legacy-dialog access denials retryable instead of refusing Rules", async () => {
    serve({
      owned: true,
      override: (method, path) =>
        method === "GET" && path === `${PROJECT}/identities`
          ? [403, { error: { message: "Access refused" } }]
          : undefined,
    });
    renderHome();
    fireEvent.click(await screen.findByRole("tab", { name: "Team" }));
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    await within(panel).findByText("Couldn’t load this project’s team.");
    fireEvent.click(within(panel).getByRole("button", { name: "Edit team" }));
    const dialog = await screen.findByTestId("factory-team-dialog");
    expect(await within(dialog).findByText("Couldn’t load this project’s team.")).toBeVisible();
    expect(within(dialog).getByRole("button", { name: "Try again" })).toBeVisible();
    expect(within(dialog).queryByText(/Config is unavailable/)).toBeNull();
  });

  it("keeps a newly created role available when refreshing the team fails", async () => {
    let created = false;
    serve({
      owned: true,
      override: (method, path) => {
        if (method === "POST" && path === `${PROJECT}/identities`) created = true;
        return created && method === "GET" && path === `${PROJECT}/identities`
          ? [503, { error: { message: "Temporary failure" } }]
          : undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "New team member");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Operator" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Handle requests" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add member" }));
    await within(dialog).findByText(/Couldn't refresh the team/);
    expect(await within(dialog).findByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Operator");
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      "Handle requests",
    );
    expect(within(dialog).getByRole("button", { name: "Start session" })).toBeEnabled();
    expect(
      within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Operator" }),
    ).toBeInTheDocument();
  });

  it("uses a successful save response even if refreshing the team then fails", async () => {
    let saved = false;
    serve({
      owned: true,
      override: (method, path, body) => {
        if (method === "PATCH" && path === `${PROJECT}/identities/orchestrator`) {
          saved = true;
          return [200, { ...LEAD, ...(body as object) }];
        }
        return saved && method === "GET" && path === `${PROJECT}/identities`
          ? [503, { error: { message: "Temporary failure" } }]
          : undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Charter" }), {
      target: { value: "Saved instructions" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await within(dialog).findByText(/Couldn't refresh the team/);
    expect(within(dialog).getByRole("button", { name: "Start session" })).not.toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("textbox", { name: "Charter" })).toHaveValue(
      "Saved instructions",
    );
  });

  it("refreshes untouched fields while preserving only locally edited overlay keys", async () => {
    let latest = {
      ...PLACED,
      name: "Designer",
      instructions: "Original",
      session_overrides: { ...PLACED.session_overrides, effort: "low" },
    };
    const recorded = serve({
      owned: false,
      level: MANAGER,
      override: (method, path) =>
        method === "GET" && path === `${PROJECT}/identities`
          ? [
              200,
              {
                object: "list",
                data: [LEAD, latest],
                next_cursor: null,
                reviewer_identity_id: null,
              },
            ]
          : undefined,
    });
    const client = renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Designer " },
    });
    latest = { ...latest, name: "Updated designer", instructions: "First remote change" };
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", PROJECT_ID, "identities"] });
    });
    await waitFor(() =>
      expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
        "First remote change",
      ),
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Updated designer");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
      target: { value: " local-model " },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Local designer" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Local instructions" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
      target: { value: "" },
    });
    latest = {
      ...latest,
      name: "Remote designer",
      instructions: "Second remote change",
      session_overrides: { ...latest.session_overrides, workspace: "/work/new" },
    };
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", PROJECT_ID, "identities"] });
    });
    await within(within(dialog).getByRole("navigation")).findByRole("button", {
      name: "Remote designer",
    });
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Local designer");
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      "Local instructions",
    );
    expect(within(dialog).getByRole("textbox", { name: "Effort" })).toHaveValue("");
    expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveValue(" local-model ");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      name: "Local designer",
      instructions: "Local instructions",
      session_overrides: {
        ...PLACED.session_overrides,
        workspace: "/work/new",
        model: "local-model",
      },
    });
  });

  it.each(["role", "create"])("locks %s fields through mutation settlement", async (kind) => {
    let finishWrite = () => {};
    let finishRefresh = () => {};
    const pendingWrite = new Promise<void>((resolve) => {
      finishWrite = resolve;
    });
    const pendingRefresh = new Promise<void>((resolve) => {
      finishRefresh = resolve;
    });
    let written = false;
    let refreshing = false;
    const recorded = serve({
      owned: true,
      override: async (method, path) => {
        if (method === "PATCH" || (method === "POST" && path === `${PROJECT}/identities`)) {
          await pendingWrite;
          written = true;
        }
        if (written && method === "GET" && path === `${PROJECT}/identities`) {
          refreshing = true;
          await pendingRefresh;
          if (kind === "role") return [503, { error: { message: "Team unavailable" } }];
        }
        return undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    if (kind === "role") {
      pick(dialog, "Designer");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    }
    if (kind === "create") {
      pick(dialog, "New team member");
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
        target: { value: "Operator" },
      });
    }
    const field = () => within(dialog).getByRole("textbox", { name: "Instructions" });
    fireEvent.change(field(), { target: { value: "Submitted value" } });
    const action = kind === "create" ? "Add member" : "Save";
    fireEvent.click(within(dialog).getByRole("button", { name: action }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(field()).toHaveAttribute("readonly");
    if (kind === "role") {
      expect(within(dialog).getByRole("button", { name: "Retire" })).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Delete Designer" })).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Start session" })).toBeDisabled();
    }
    expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveAttribute("readonly");
    if (kind === "create")
      expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveAttribute("readonly");
    await act(async () => finishWrite());
    await waitFor(() => expect(refreshing).toBe(true));
    expect(field()).toHaveAttribute("readonly");
    if (kind === "role") {
      expect(within(dialog).getByRole("button", { name: "Retire" })).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Delete Designer" })).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Start session" })).toBeDisabled();
    }
    expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveAttribute("readonly");
    if (kind === "create")
      expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveAttribute("readonly");
    await act(async () => finishRefresh());
    await waitFor(() => expect(field()).not.toHaveAttribute("readonly"));
    expect(field()).toHaveValue("Submitted value");
    if (kind === "create") {
      expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Operator");
      expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    } else {
      expect(within(dialog).getByText(SNAPSHOT_NOTE)).toBeInTheDocument();
    }
  });

  it.each(["retire", "restore", "delete"])(
    "locks editing while %s settles across pane remounts",
    async (action) => {
      let finishWrite = () => {};
      let finishRefresh = () => {};
      const pendingWrite = new Promise<void>((resolve) => {
        finishWrite = resolve;
      });
      const pendingRefresh = new Promise<void>((resolve) => {
        finishRefresh = resolve;
      });
      let written = false;
      let refreshing = false;
      const recorded = serve({
        owned: true,
        identities: [
          LEAD,
          {
            ...DESIGNER,
            retired: action === "restore" ? { retired_at: 1, reason: "Paused" } : null,
          },
        ],
        override: async (method, path) => {
          if (method === "POST" || method === "DELETE") {
            await pendingWrite;
            written = true;
          }
          if (written && method === "GET" && path === `${PROJECT}/identities`) {
            refreshing = true;
            await pendingRefresh;
            return [503, { error: { message: "Team unavailable" } }];
          }
          return undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      const roleName = action === "restore" ? "Designer(retired)" : "Designer";
      pick(dialog, roleName);
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
        target: { value: "Unsaved draft" },
      });
      if (action === "retire") {
        fireEvent.click(within(dialog).getByRole("button", { name: "Retire" }));
        fireEvent.change(within(dialog).getByRole("textbox", { name: "Why retire this role" }), {
          target: { value: "Paused" },
        });
        fireEvent.click(within(dialog).getByRole("button", { name: "Retire Designer" }));
      } else if (action === "delete") {
        fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
        fireEvent.click(within(dialog).getByRole("button", { name: "Delete Designer" }));
      } else fireEvent.click(within(dialog).getByRole("button", { name: "Restore Designer" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
      fireEvent.submit(within(dialog).getByRole("button", { name: "Save" }).closest("form")!);
      expect(writes(recorded)).toHaveLength(1);
      pick(dialog, "Lead");
      pick(dialog, roleName);
      expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveAttribute(
        "readonly",
      );
      expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveAttribute("readonly");
      expect(within(dialog).getByRole("button", { name: "Delete" })).toBeDisabled();
      await act(async () => finishWrite());
      await waitFor(() => expect(refreshing).toBe(true));
      if (action !== "delete") {
        expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveAttribute(
          "readonly",
        );
        expect(within(dialog).getByRole("button", { name: "Delete" })).toBeDisabled();
      }
      await act(async () => finishRefresh());
      await within(dialog).findByText(/Your changes are kept/);
      if (action === "delete") {
        expect(
          within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Lead" }),
        ).toHaveAttribute("aria-current", "true");
        expect(
          within(within(dialog).getByRole("navigation")).queryByRole("button", {
            name: "Designer",
          }),
        ).toBeNull();
      } else {
        await waitFor(() =>
          expect(within(dialog).getByRole("textbox", { name: "Instructions" })).not.toHaveAttribute(
            "readonly",
          ),
        );
        expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
          DESIGNER.instructions,
        );
        expect(
          within(dialog).getByRole("button", {
            name: action === "retire" ? "Restore Designer" : "Retire",
          }),
        ).toBeEnabled();
      }
      expect(writes(recorded)).toHaveLength(1);
    },
  );

  it("keeps the current draft when a background team refresh fails", async () => {
    let failRefresh = false;
    serve({
      owned: true,
      override: (method, path) =>
        method === "GET" && path === `${PROJECT}/identities` && failRefresh
          ? [503, { error: { message: "Temporary failure" } }]
          : undefined,
    });
    const client = renderHome();
    const dialog = await openTeam();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Charter" }), {
      target: { value: "Keep this draft" },
    });
    failRefresh = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", PROJECT_ID, "identities"] });
    });
    expect(await within(dialog).findByText(/Couldn't refresh the team/)).toBeInTheDocument();
    expect(within(dialog).getByRole("textbox", { name: "Charter" })).toHaveValue("Keep this draft");
  });

  it.each([
    { owned: false, level: MANAGER, creatorControls: true, allowed: true },
    { owned: false, level: MANAGER, creatorControls: false, allowed: false },
    { owned: false, level: EDITOR, creatorControls: false, allowed: false },
    { owned: true, level: MANAGER, creatorControls: false, allowed: true },
    { owned: true, level: MANAGER, creatorControls: undefined, allowed: true },
    { owned: false, level: MANAGER, creatorControls: undefined, allowed: false },
  ])("uses creator controls for non-Lead Start: %j", async ({ allowed, ...permissions }) => {
    const recorded = serve({ ...permissions, identities: [LEAD, DESIGNER] });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    expect(within(dialog).queryByRole("button", { name: "Start session" }) !== null).toBe(allowed);
    expect(within(dialog).queryByRole("button", { name: "Stop session" })).toBeNull();
    if (allowed) {
      fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(`/c/${NEW_SESSION}`),
      );
      expect(writes(recorded)).toContainEqual({
        method: "POST",
        path: `${PROJECT}/identities/${DESIGNER_ID}/session`,
        body: undefined,
      });
    }
  });

  it.each([true, false])(
    "uses creator controls in retired-role guidance (%s)",
    async (creatorControls) => {
      serve({
        owned: false,
        level: MANAGER,
        creatorControls,
        identities: [LEAD, { ...DESIGNER, retired: { retired_at: 1, reason: "Paused" } }],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer(retired)");
      expect(
        within(dialog).getByText(
          creatorControls
            ? "Restore this role to start its sessions."
            : "A retired role starts no sessions.",
        ),
      ).toBeVisible();
    },
  );

  it("keeps Stop hidden for a Manager's live non-Lead role", async () => {
    serve({
      owned: false,
      level: MANAGER,
      creatorControls: true,
      identities: [LEAD, { ...DESIGNER, active_session_id: LIVE_SESSION }],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    expect(within(dialog).getByRole("button", { name: "Open session" })).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: "Stop session" })).toBeNull();
  });

  it("starts a role's session through its start route, with no body, and opens it", async () => {
    let waiting = true;
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      connectSshHost: async () => ({ ok: true, identity: null }),
    });
    const recorded = serve({
      owned: true,
      override: (method, path) =>
        waiting && method === "POST" && path === `${PROJECT}/identities/${DESIGNER_ID}/session`
          ? [
              400,
              {
                error: {
                  code: "factory_role_agent_required",
                  message: "Connect a host to start the Designer",
                },
              },
            ]
          : undefined,
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));

    await within(dialog).findByRole("button", { name: "Connect a host to start the Designer" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Unsaved role instructions" },
    });
    fireEvent.click(
      await within(dialog).findByRole("button", {
        name: "Connect a host to start the Designer",
      }),
    );
    const connect = await screen.findByRole("dialog", { name: "Connect a host" });
    expect(within(connect).getByText(/omni host --server/)).toBeVisible();
    const destination = await within(connect).findByTestId("ssh-connect-destination");
    fireEvent.change(destination, { target: { value: "example-host" } });
    fireEvent.click(within(connect).getByTestId("ssh-connect-submit"));
    expect(await within(connect).findByTestId("ssh-connect-message")).toHaveTextContent(
      "example-host is connected",
    );
    expect(recorded.filter((call) => call.method === "PATCH")).toEqual([]);
    fireEvent.click(within(connect).getByRole("button", { name: "Close" }));
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      "Unsaved role instructions",
    );
    const start = within(dialog).getByRole("button", { name: "Start session" });
    expect(start).toBeDisabled();
    fireEvent.click(start);
    expect(writes(recorded)).toEqual([
      { method: "POST", path: `${PROJECT}/identities/${DESIGNER_ID}/session`, body: undefined },
    ]);
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: DESIGNER.instructions },
    });
    waiting = false;
    fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`/c/${NEW_SESSION}`),
    );
    expect(writes(recorded)).toEqual([
      { method: "POST", path: `${PROJECT}/identities/${DESIGNER_ID}/session`, body: undefined },
      { method: "POST", path: `${PROJECT}/identities/${DESIGNER_ID}/session`, body: undefined },
    ]);
  });

  it("opens the Lead's live session instead of starting another", async () => {
    const recorded = serve({
      owned: true,
      identities: [{ ...LEAD, active_session_id: LIVE_SESSION }, REVIEWER],
      override: (method, path) =>
        method === "POST" && path === `${PROJECT}/identities/orchestrator/session`
          ? [200, { identity_id: "orchestrator", session_id: LIVE_SESSION, created: false }]
          : undefined,
    });
    renderHome();
    const dialog = await openTeam();
    expect(within(dialog).queryByRole("button", { name: "Start session" })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Open session" }));

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`/c/${LIVE_SESSION}`),
    );
    expect(writes(recorded)).toEqual([
      { method: "POST", path: `${PROJECT}/identities/orchestrator/session`, body: undefined },
    ]);
  });

  it.each([
    [false, false],
    [false, true],
    [true, false],
    [true, true],
  ])("keeps older-server Lead actions at owner=%s live=%s", async (owned, live) => {
    const recorded = serve({
      owned,
      level: MANAGER,
      leadSessionControls: false,
      identities: [{ ...LEAD, active_session_id: live ? LIVE_SESSION : null }],
    });
    renderHome();
    const dialog = await openTeam();
    expect(within(dialog).queryByRole("button", { name: "Stop session" })).toBeNull();
    if (owned) {
      expect(
        within(dialog).getByRole("button", { name: live ? "Open session" : "Start session" }),
      ).toBeVisible();
    } else if (live) {
      fireEvent.click(within(dialog).getByRole("link", { name: "Open session" }));
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(`/c/${LIVE_SESSION}`),
      );
    } else {
      expect(within(dialog).queryByRole("button", { name: "Start session" })).toBeNull();
      expect(
        within(dialog).getByText(
          "Only the project owner or a team project Manager starts Lead’s sessions.",
        ),
      ).toBeVisible();
    }
    expect(writes(recorded)).toEqual([]);
  });

  it.each([MANAGER, EDITOR, VIEWER])(
    "keeps non-Lead starts owner-only at level %s",
    async (level) => {
      const recorded = serve({
        owned: false,
        level,
        identities: [LEAD, { ...DESIGNER, active_session_id: LIVE_SESSION }],
      });
      renderHome();
      const dialog = await openTeam();
      if (level === MANAGER) {
        expect(within(dialog).getByRole("button", { name: "Start session" })).toBeVisible();
      } else {
        expect(within(dialog).queryByRole("button", { name: /session/ })).toBeNull();
        expect(
          within(dialog).getByText(
            "Only the project owner or a Manager starts the Lead’s sessions.",
          ),
        ).toBeVisible();
      }
      pick(dialog, "Designer");
      expect(within(dialog).getByRole("link", { name: "Open session" })).toHaveAttribute(
        "href",
        `/c/${LIVE_SESSION}`,
      );
      expect(writes(recorded)).toEqual([]);
    },
  );

  it("resends a role Start with the host key from a wrong_replica refusal", async () => {
    const startPath = `${PROJECT}/identities/${REVIEWER_ID}/session`;
    const sliceKeys: (string | null)[] = [];
    const recorded = serve({
      owned: true,
      override: (method, path, _body, headers) => {
        if (method !== "POST" || path !== startPath) return undefined;
        sliceKeys.push(headers.get(SLICE_KEY_HEADER));
        if (sliceKeys.length === 1) {
          return [400, { error: { code: "wrong_replica", slice_key: "host-key" } }];
        }
        return undefined;
      },
    });

    await expect(startIdentitySession(PROJECT_ID, REVIEWER_ID)).resolves.toEqual({
      identity_id: REVIEWER_ID,
      session_id: NEW_SESSION,
      created: true,
    });
    expect(recorded).toHaveLength(2);
    expect(sliceKeys[1]).toBe("host-key");
  });

  it.each([false, true])("explains a fresh Lead session with previous=%s", async (previous) => {
    const notice = "Started a new session because the previous session is no longer resumable.";
    const info = vi.spyOn(toast, "info").mockReturnValue("fresh-session");
    try {
      serve({
        owned: true,
        override: (method, path) => {
          if (method === "POST" && path === `${PROJECT}/identities/orchestrator/session`) {
            return [
              200,
              {
                identity_id: "orchestrator",
                session_id: NEW_SESSION,
                created: true,
                ...(previous && { previous_session_id: LIVE_SESSION, session_notice: notice }),
              },
            ];
          }
          return undefined;
        },
      });
      await startIdentitySession(PROJECT_ID, "orchestrator");
      if (previous) {
        expect(info).toHaveBeenCalledWith(notice, {
          action: { label: "Open previous session", onClick: expect.any(Function) },
        });
      } else {
        // A plain first start needs no notice.
        expect(info).not.toHaveBeenCalled();
      }
    } finally {
      info.mockRestore();
    }
  });

  it("links the previous session under the deployment base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    try {
      expect(previousSessionHref("conv 1")).toBe("/proxy/6767/c/conv%201");
    } finally {
      delete window.__OMNIGENT_BASE_PATH__;
    }
    expect(previousSessionHref("conv 1")).toBe("/c/conv%201");
  });

  it.each(["owner-host", null])(
    "lets a Manager stop and resume the same Lead session (%s)",
    async (sliceKey) => {
      // A shared-project journey guards the controls, bodyless requests and provenance together.
      let running = false;
      let stopped = false;
      let stopRequests = 0;
      const recorded = serve({
        owned: false,
        level: MANAGER,
        override: (method, path, _body, headers) => {
          if (method === "POST" && path === `${PROJECT}/identities/orchestrator/session`) {
            running = true;
            return [
              200,
              { identity_id: "orchestrator", session_id: LIVE_SESSION, created: !stopped },
            ];
          }
          if (method === "POST" && path === `${PROJECT}/identities/orchestrator/session/stop`) {
            if (stopRequests++ === 0) {
              return [
                400,
                {
                  error: {
                    code: "wrong_replica",
                    message: "Use the Lead's replica",
                    slice_key: sliceKey,
                  },
                },
              ];
            }
            expect(headers.get(SLICE_KEY_HEADER)).toBe(sliceKey ?? "");
            running = false;
            stopped = true;
            return [200, { session_id: LIVE_SESSION, stopped: true }];
          }
          if (method === "GET" && path === `${PROJECT}/identities`) {
            return [
              200,
              {
                object: "list",
                next_cursor: null,
                data: [
                  {
                    ...LEAD,
                    active_session_id: running || stopped ? LIVE_SESSION : null,
                    ...((running || stopped) && { session_started_by: "riley.stone@example.com" }),
                  },
                ],
                router_identity_id: "orchestrator",
                lead_session_controls: true,
              },
            ];
          }
          return undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(`/c/${LIVE_SESSION}`),
      );
      cleanup();
      renderHome();
      const runningDialog = await openTeam();
      expect(await within(runningDialog).findByText("Started by Riley Stone")).toBeVisible();
      fireEvent.click(within(runningDialog).getByRole("button", { name: "Stop session" }));
      await waitFor(() => expect(stopRequests).toBe(2));
      const resume = within(runningDialog).getByRole("button", { name: "Open session" });
      await waitFor(() => expect(resume).toBeEnabled());
      fireEvent.click(resume);
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(`/c/${LIVE_SESSION}`),
      );
      expect(writes(recorded)).toEqual([
        { method: "POST", path: `${PROJECT}/identities/orchestrator/session`, body: undefined },
        {
          method: "POST",
          path: `${PROJECT}/identities/orchestrator/session/stop`,
          body: undefined,
        },
        {
          method: "POST",
          path: `${PROJECT}/identities/orchestrator/session/stop`,
          body: undefined,
        },
        { method: "POST", path: `${PROJECT}/identities/orchestrator/session`, body: undefined },
      ]);
    },
  );

  it("lets a Manager edit the Lead, and retire and delete roles", async () => {
    const recorded = serve({ owned: false, level: MANAGER });
    renderHome();
    const dialog = await openTeam();
    expect(within(dialog).queryByRole("textbox", { name: "Name" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /Retire/ })).toBeNull();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Charter" }), {
      target: { value: "Batch reviews daily." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByText(SNAPSHOT_NOTE)).toBeInTheDocument();

    pick(dialog, "Designer");
    fireEvent.click(within(dialog).getByRole("button", { name: "Retire" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Why retire this role" }), {
      target: { value: "Design is done " },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Retire Designer" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(2));
    await within(dialog).findByRole("button", { name: "Restore Designer" });
    expect(within(dialog).getByText("Retired: Design is done")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete Designer" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(3));
    await waitFor(() =>
      expect(within(dialog).queryByRole("button", { name: /Designer/ })).toBeNull(),
    );
    expect(writes(recorded)).toEqual([
      {
        method: "PATCH",
        path: `${PROJECT}/identities/orchestrator`,
        body: JSON.stringify({ instructions: "Batch reviews daily." }),
      },
      {
        method: "POST",
        path: `${PROJECT}/identities/${DESIGNER_ID}/retire`,
        body: JSON.stringify({ reason: "Design is done" }),
      },
      { method: "DELETE", path: `${PROJECT}/identities/${DESIGNER_ID}`, body: undefined },
    ]);
  });

  it.each([
    { action: "retire", reviewerMode: "scalar" },
    { action: "restore", reviewerMode: "scalar" },
    { action: "delete", reviewerMode: "list" },
    { action: "delete", reviewerMode: "scalar" },
  ])(
    "keeps a successful $action visible when the following refresh fails ($reviewerMode reviewers)",
    async ({ action, reviewerMode }) => {
      let changed = false;
      const legacyDeletion = action === "delete" && reviewerMode === "scalar";
      const recorded = serve({
        owned: true,
        identities: [
          LEAD,
          { ...REVIEWER, reviewer: !legacyDeletion },
          {
            ...DESIGNER,
            reviewer: legacyDeletion,
            agent_id: null,
            session_overrides: { agent_id: "ag_claude" },
            retired: action === "restore" ? { retired_at: 1, reason: "Paused" } : null,
          },
        ],
        reviewerIds:
          action === "delete" && reviewerMode === "list"
            ? [DESIGNER_ID, "orchestrator"]
            : undefined,
        override: (method, path) => {
          if (method === "POST" || method === "DELETE") changed = true;
          return changed && method === "GET" && path === `${PROJECT}/identities`
            ? [503, { error: { message: "Temporary failure" } }]
            : undefined;
        },
      });
      const client = renderHome();
      const dialog = await openTeam();
      if (legacyDeletion) {
        pick(dialog, "Routing");
        expect(within(dialog).getByRole("combobox", { name: "Reviewer" })).toHaveTextContent(
          "Designer",
        );
      }
      pick(dialog, action === "restore" ? "Designer(retired)" : "Designer");
      if (action === "restore") {
        fireEvent.click(within(dialog).getByRole("button", { name: "Restore Designer" }));
      } else if (action === "delete") {
        fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
        fireEvent.click(within(dialog).getByRole("button", { name: "Delete Designer" }));
      } else {
        fireEvent.click(within(dialog).getByRole("button", { name: "Retire" }));
        fireEvent.change(within(dialog).getByRole("textbox", { name: "Why retire this role" }), {
          target: { value: "Paused" },
        });
        fireEvent.click(within(dialog).getByRole("button", { name: "Retire Designer" }));
      }
      await within(dialog).findByText(/Couldn't refresh the team/);
      if (action === "delete") {
        expect(
          within(within(dialog).getByRole("navigation")).queryByRole("button", {
            name: "Designer",
          }),
        ).toBeNull();
        expect(
          within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Lead" }),
        ).toHaveAttribute("aria-current", "true");
        pick(dialog, "Routing");
        if (reviewerMode === "list") {
          const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
          expect(within(reviewers).getAllByRole("listitem")).toHaveLength(1);
          expect(within(reviewers).getByText("Lead (first)")).toBeInTheDocument();
          await pickOption(reviewers, "Add reviewer", "Reviewer");
          await waitFor(() => expect(within(reviewers).getAllByRole("listitem")).toHaveLength(2));
          expect(JSON.parse(writes(recorded).at(-1)!.body!)).toEqual({
            identity_ids: ["orchestrator", REVIEWER_ID],
          });
        } else {
          const cached = client.getQueryData(factoryKeys.identities(PROJECT_ID));
          expect(cached).toMatchObject({ reviewer_identity_id: null });
          expect(cached).not.toHaveProperty("reviewer_identity_ids");
          const reviewer = within(dialog).getByRole("combobox", { name: "Reviewer" });
          expect(reviewer).toHaveTextContent("Project owner");
          await pickOption(dialog, "Reviewer", "Reviewer");
          await waitFor(() => expect(reviewer).toHaveTextContent("Reviewer"));
          expect(JSON.parse(writes(recorded).at(-1)!.body!)).toEqual({ identity_id: REVIEWER_ID });
        }
      } else if (action === "retire") {
        expect(within(dialog).getByText("Retired: Paused")).toBeInTheDocument();
        await waitFor(() =>
          expect(within(dialog).getByRole("button", { name: "Restore Designer" })).toBeEnabled(),
        );
        expect(within(dialog).queryByRole("button", { name: "Retire" })).toBeNull();
      } else {
        expect(within(dialog).queryByText("Retired: Paused")).toBeNull();
        await waitFor(() =>
          expect(within(dialog).getByRole("button", { name: "Retire" })).toBeEnabled(),
        );
      }
      if (action !== "delete") {
        expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
        expect(within(dialog).getByRole("combobox", { name: "Agent" })).toHaveTextContent(
          "Project default",
        );
      }
    },
  );

  it("shows a refused save or start inline, keeps the draft, and retries the start", async () => {
    let starts = 0;
    serve({
      owned: true,
      override: (method, path) => {
        if (method === "PATCH" && path === `${PROJECT}/identities/${REVIEWER_ID}`) {
          return [
            403,
            {
              error: { code: "forbidden", message: "Only the project owner, in person, can edit" },
            },
          ];
        }
        // The role's session isn't ready the first time, as while a host is still starting.
        if (method === "POST" && path.endsWith("/session") && (starts += 1) === 1) {
          return [
            503,
            {
              error: {
                code: "unavailable",
                message: "The role session has not finished starting; retry the request",
              },
            },
          ];
        }
        return undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Reviewer");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Review everything." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "You can't do this: Only the project owner, in person, can edit",
    );
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      "Review everything.",
    );
    expect(within(dialog).queryByText(SNAPSHOT_NOTE)).toBeNull();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "" },
    });

    fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));
    await waitFor(() =>
      expect(
        within(dialog).getByText("The role session has not finished starting; retry the request"),
      ).toBeInTheDocument(),
    );
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/Payments");
    fireEvent.click(within(dialog).getByRole("button", { name: "Start session" }));
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent(NEW_SESSION));
  });
});

function OwnershipProbe() {
  const { owner, pending } = useFactoryProject("Payments");
  return <output>{!pending && owner ? "Owned project" : "Resolving folder"}</output>;
}

describe("Factory routing and opt-in", () => {
  /** Opens Config → Agent teams → Routing and returns its single Reviewer section. */
  async function openReviewerSection(stageName: string | null = "the review stage") {
    const editor = await openTeam();
    pick(editor, "Routing");
    const sections = within(editor).getAllByRole("group", { name: "Reviewer" });
    expect(sections).toHaveLength(1);
    expect(within(editor).queryByRole("region", { name: "Reviewer setup" })).toBeNull();
    expect(
      within(sections[0]).getByText(
        stageName === null
          ? "This project has no review stage, so the reviewer doesn't get tickets yet."
          : `The reviewer gets each ticket when it moves to ${stageName}.`,
      ),
    ).toBeInTheDocument();
    return sections[0];
  }

  it.each(["ordered", "scalar"] as const)(
    "chooses a missing reviewer in one Config section (%s)",
    async (mode) => {
      const ordered = mode === "ordered";
      const recorded = serve({
        owned: true,
        betaAvailable: true,
        ...(ordered
          ? { reviewerIds: [] }
          : { identities: [LEAD, { ...REVIEWER, reviewer: false }, DESIGNER] }),
        reviewStage: "open",
      });
      renderHome();
      fireEvent.click(await screen.findByRole("tab", { name: "Team: Reviewer not set" }));
      const panel = await screen.findByRole("tabpanel", { name: "Team" });
      expect(
        await within(panel).findByRole("region", { name: "Needs attention" }),
      ).toHaveTextContent("No reviewer — Set up a reviewer for tickets in the Open stage");
      const section = await openReviewerSection("Open");
      expect(
        within(section).getByText("No reviewer: you review changes yourself."),
      ).toBeInTheDocument();
      await pickOption(section, ordered ? "Add reviewer" : "Reviewer", "Reviewer");
      await waitFor(() =>
        expect(writes(recorded).at(-1)).toEqual({
          method: "PUT",
          path: `${PROJECT}/factory/reviewer`,
          body: JSON.stringify(
            ordered ? { identity_ids: [REVIEWER_ID] } : { identity_id: REVIEWER_ID },
          ),
        }),
      );
      if (ordered) expect(await within(section).findByText("Reviewer (first)")).toBeInTheDocument();
      else
        await waitFor(() =>
          expect(within(section).getByRole("combobox", { name: "Reviewer" })).toHaveTextContent(
            "Reviewer",
          ),
        );
      fireEvent.click(await screen.findByRole("tab", { name: "Team" }));
      const repairedPanel = await screen.findByRole("tabpanel", { name: "Team" });
      await within(repairedPanel).findByRole("list", { name: "Team members" });
      expect(within(repairedPanel).queryByRole("region", { name: "Needs attention" })).toBeNull();
    },
  );

  it.each([undefined, null, "open", "missing"])(
    "explains owner review with no approvals (review stage: %s)",
    async (reviewStage) => {
      serve({
        owned: true,
        betaAvailable: true,
        reviewerIds: [],
        reviewStage,
        workRules: { format: 3, kinds: [], approvals: [] },
      });
      renderHome();
      const section = await openReviewerSection(
        reviewStage === undefined ? "the review stage" : reviewStage === "open" ? "Open" : null,
      );
      expect(
        within(section).getByText("No reviewer: you review changes yourself."),
      ).toBeInTheDocument();
      expect(within(section).getByRole("combobox", { name: "Add reviewer" })).toBeEnabled();
      expect(screen.queryByText("Automatic review handoffs need a configured role.")).toBeNull();
    },
  );

  it.each(
    [
      { viewer: "a Manager", level: MANAGER, canManage: true },
      { viewer: "a Viewer", level: VIEWER, canManage: false },
    ].flatMap((viewer) => [
      { ...viewer, mode: "ordered" },
      { ...viewer, mode: "scalar" },
    ]),
  )("shows owner-aware Reviewer copy to $viewer ($mode)", async ({ level, canManage, mode }) => {
    const ordered = mode === "ordered";
    serve({
      owned: false,
      level,
      betaAvailable: true,
      identities: [LEAD, { ...REVIEWER, reviewer: false }, DESIGNER],
      ...(ordered && { reviewerIds: [] }),
      reviewStage: "open",
    });
    renderHome();
    const section = await openReviewerSection("Open");
    expect(
      within(section).getByText("No reviewer: the project owner reviews changes."),
    ).toBeInTheDocument();
    expect(section).not.toHaveTextContent("you review changes yourself");
    const picker = within(section).getByRole("combobox", {
      name: ordered ? "Add reviewer" : "Reviewer",
    });
    if (canManage) expect(picker).toBeEnabled();
    else expect(picker).toBeDisabled();
  });

  it("leaves Reviewer setup out of project settings", async () => {
    const recorded = serve({ owned: true, reviewerIds: [], reviewStage: "open" });
    renderOptIn(true);
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByRole("region", { name: "Reviewer setup" })).toBeNull();
    expect(recorded.filter(({ path }) => path.split("?")[0] === `${PROJECT}/identities`)).toEqual(
      [],
    );
  });

  it("keeps cached reviewers visible when the team refresh fails", async () => {
    let failIdentityReads = false;
    const recorded = serve({
      owned: true,
      betaAvailable: true,
      reviewerIds: [REVIEWER_ID],
      override: (method, path) =>
        failIdentityReads && method === "GET" && path === `${PROJECT}/identities`
          ? [503, { error: { message: "Temporary failure" } }]
          : undefined,
    });
    const client = renderHome();
    const section = await openReviewerSection();
    expect(within(section).getByText("Reviewer (first)")).toBeInTheDocument();
    failIdentityReads = true;
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) }));
    const editor = screen.getByTestId("factory-team-editor");
    expect(await within(editor).findByRole("alert")).toHaveTextContent(
      "Couldn't refresh the team. Your changes are kept.",
    );
    expect(within(section).getByText("Reviewer (first)")).toBeInTheDocument();
    const readsBeforeRetry = recorded.filter(
      ({ method, path }) => method === "GET" && path.split("?")[0] === `${PROJECT}/identities`,
    ).length;
    failIdentityReads = false;
    fireEvent.click(within(editor).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(within(editor).queryByRole("alert")).toBeNull());
    expect(
      recorded.filter(
        ({ method, path }) => method === "GET" && path.split("?")[0] === `${PROJECT}/identities`,
      ),
    ).toHaveLength(readsBeforeRetry + 1);
  });

  it.each(["ordered", "scalar"] as const)(
    "keeps the %s reviewer picker usable after a rejected write",
    async (mode) => {
      const ordered = mode === "ordered";
      serve({
        owned: true,
        betaAvailable: true,
        ...(ordered
          ? { reviewerIds: [] }
          : { identities: [LEAD, { ...REVIEWER, reviewer: false }, DESIGNER] }),
        override: (method, path) =>
          method === "PUT" && path === `${PROJECT}/factory/reviewer`
            ? [403, { error: { message: "Reviewer selection was rejected" } }]
            : undefined,
      });
      renderHome();
      const section = await openReviewerSection();
      const label = ordered ? "Add reviewer" : "Reviewer";
      await pickOption(section, label, "Reviewer");
      const editor = screen.getByTestId("factory-team-editor");
      expect(await within(editor).findByRole("alert")).toHaveTextContent(
        "Reviewer selection was rejected",
      );
      expect(
        within(section).getByText("No reviewer: you review changes yourself."),
      ).toBeInTheDocument();
      expect(within(section).getByRole("combobox", { name: label })).toBeEnabled();
    },
  );

  it("retains cached ownership after a failed project-list refresh", async () => {
    let failed = false;
    serve({
      owned: true,
      override: (_method, path) =>
        failed && path === "/v1/sessions/projects"
          ? [503, { error: { code: "unavailable", message: "Unavailable" } }]
          : undefined,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory: true } }}
        >
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <OwnershipProbe />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Owned project");
    failed = true;
    await act(async () => {
      await client.refetchQueries({ queryKey: ["projects"] });
    });
    expect(client.getQueryState(["projects"])?.status).toBe("error");
    expect(screen.getByText("Owned project")).toBeInTheDocument();
  });

  // The standard picker must preserve role and default payloads even when refresh is refused.
  it.each([false, true])(
    "lets a Manager choose the router and a scalar Reviewer (refresh fails: %s)",
    async (failRefresh) => {
      let written = false;
      let refuseSave = false;
      const recorded = serve({
        owned: false,
        level: MANAGER,
        override: (method, path) => {
          if (method === "PUT" && refuseSave)
            return [403, { error: { message: "Routing change refused" } }];
          if (method === "PUT") written = true;
          return failRefresh && written && method === "GET" && path === `${PROJECT}/identities`
            ? [503, { error: { message: "Team unavailable" } }]
            : undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      const reviewer = within(dialog).getByRole("combobox", { name: "Reviewer" });
      expect(reviewer).not.toBeDisabled();
      await pickOption(dialog, "Reviewer", "Designer");
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(writes(recorded)[0]).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/reviewer`,
        body: JSON.stringify({ identity_id: DESIGNER_ID }),
      });
      await waitFor(() => expect(reviewer).toHaveTextContent("Designer"));
      await pickOption(dialog, "Receives routed events", "Designer");
      await waitFor(() => expect(writes(recorded)).toHaveLength(2));
      expect(writes(recorded)[1]).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/router`,
        body: JSON.stringify({ identity_id: DESIGNER_ID }),
      });
      await waitFor(() =>
        expect(
          within(dialog).getByRole("combobox", { name: "Receives routed events" }),
        ).not.toBeDisabled(),
      );
      expect(
        within(dialog).getByRole("combobox", { name: "Receives routed events" }),
      ).toHaveTextContent("Designer");
      expect(
        recorded.filter(
          (call) => call.method === "GET" && call.path.startsWith(`${PROJECT}/identities`),
        ).length,
      ).toBeGreaterThan(1);
      await pickOption(dialog, "Receives routed events", "Use project default routing");
      await waitFor(() => expect(writes(recorded)).toHaveLength(3));
      expect(writes(recorded)[2]).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/router`,
        body: JSON.stringify({ identity_id: null }),
      });
      await waitFor(() =>
        expect(
          within(dialog).getByRole("combobox", { name: "Receives routed events" }),
        ).toHaveTextContent("Lead"),
      );
      refuseSave = true;
      await pickOption(dialog, "Receives routed events", "Designer");
      expect(await within(dialog).findByText(/Routing change refused/)).toBeInTheDocument();
      expect(writes(recorded)[3]).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/router`,
        body: JSON.stringify({ identity_id: DESIGNER_ID }),
      });
      expect(
        within(dialog).getByRole("combobox", { name: "Receives routed events" }),
      ).toHaveTextContent("Lead");
    },
  );

  // The legacy reviewer picker must retain the confirmed value across a failed refresh.
  it.each([false, true])(
    "lets the owner choose a Reviewer (refresh fails: %s)",
    async (failRefresh) => {
      let written = false;
      const recorded = serve({
        owned: true,
        override: (method, path) => {
          if (method === "GET" && path === `${PROJECT}/identities` && !written) {
            return [
              200,
              {
                object: "list",
                data: [LEAD, { ...DESIGNER, reviewer: true }, REVIEWER],
                next_cursor: null,
                router_identity_id: "orchestrator",
                reviewer_identity_id: REVIEWER_ID,
              },
            ];
          }
          if (method === "PUT") written = true;
          return failRefresh && written && method === "GET" && path === `${PROJECT}/identities`
            ? [503, { error: { message: "Team unavailable" } }]
            : undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      expect(within(dialog).getByRole("combobox", { name: "Reviewer" })).toHaveTextContent(
        "Reviewer",
      );
      await pickOption(dialog, "Reviewer", "Designer");
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(writes(recorded)[0]).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/reviewer`,
        body: JSON.stringify({ identity_id: DESIGNER_ID }),
      });
      await waitFor(() =>
        expect(within(dialog).getByRole("combobox", { name: "Reviewer" })).not.toBeDisabled(),
      );
      expect(within(dialog).getByRole("combobox", { name: "Reviewer" })).toHaveTextContent(
        "Designer",
      );
      expect(
        recorded.filter(
          (call) => call.method === "GET" && call.path.startsWith(`${PROJECT}/identities`),
        ).length,
      ).toBeGreaterThan(1);
    },
  );

  // Guard ordered replacement payloads and the committed cache when a refresh fails.
  it.each([false, true])(
    "preserves all reviewers when adding and removing (refresh fails: %s)",
    async (failRefresh) => {
      let written = false;
      const recorded = serve({
        owned: true,
        identities: [LEAD, DESIGNER, REVIEWER],
        reviewerIds: [REVIEWER_ID, DESIGNER_ID],
        override: (method, path) => {
          if (method === "PUT") written = true;
          return failRefresh && written && method === "GET" && path === `${PROJECT}/identities`
            ? [503, { error: { message: "Team unavailable" } }]
            : undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
      expect(
        within(reviewers)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(["Reviewer (first)Remove", "DesignerRemove"]);
      await pickOption(reviewers, "Add reviewer", "Lead");
      await waitFor(() => expect(within(reviewers).getAllByRole("listitem")).toHaveLength(3));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        identity_ids: [REVIEWER_ID, DESIGNER_ID, "orchestrator"],
      });
      await waitFor(() =>
        expect(
          within(reviewers).getByRole("button", { name: "Remove reviewer Designer" }),
        ).not.toBeDisabled(),
      );
      fireEvent.click(within(reviewers).getByRole("button", { name: "Remove reviewer Designer" }));
      await waitFor(() => expect(within(reviewers).getAllByRole("listitem")).toHaveLength(2));
      expect(JSON.parse(writes(recorded)[1].body!)).toEqual({
        identity_ids: [REVIEWER_ID, "orchestrator"],
      });
      pick(dialog, "Lead");
      expect(
        within(dialog).getByText("Reviewer", { selector: '[data-slot="badge"]' }),
      ).toBeInTheDocument();
    },
  );

  it.each([VIEWER, EDITOR])(
    "keeps multiple reviewers read-only at shared level %s",
    async (level) => {
      const recorded = serve({ owned: false, level, reviewerIds: [REVIEWER_ID, DESIGNER_ID] });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
      expect(within(reviewers).getAllByRole("listitem")).toHaveLength(2);
      expect(within(reviewers).getByRole("combobox")).toBeDisabled();
      expect(within(reviewers).getByRole("status")).toHaveTextContent(
        "Only project owners and Managers can edit reviewers.",
      );
      for (const button of within(reviewers).getAllByRole("button")) expect(button).toBeDisabled();
      fireEvent.pointerDown(within(reviewers).getByRole("combobox"), {
        button: 0,
        pointerType: "mouse",
      });
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(writes(recorded)).toEqual([]);
    },
  );

  it("explains when no eligible reviewer can be added", async () => {
    serve({ owned: true, identities: [LEAD], reviewerIds: ["orchestrator"] });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Routing");
    const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
    expect(within(reviewers).getByRole("combobox", { name: "Add reviewer" })).toBeDisabled();
    expect(within(reviewers).getByRole("status")).toHaveTextContent(
      "No eligible roles are available to add.",
    );
  });

  it("lets a shared Manager add and remove ordered reviewers", async () => {
    const recorded = serve({
      owned: false,
      level: MANAGER,
      reviewerIds: [REVIEWER_ID, DESIGNER_ID],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Routing");
    const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
    const picker = within(reviewers).getByRole("combobox", { name: "Add reviewer" });
    expect(picker).not.toBeDisabled();
    await pickOption(reviewers, "Add reviewer", "Lead");
    await waitFor(() => expect(within(reviewers).getAllByRole("listitem")).toHaveLength(3));
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      identity_ids: [REVIEWER_ID, DESIGNER_ID, "orchestrator"],
    });
    fireEvent.click(within(reviewers).getByRole("button", { name: "Remove reviewer Designer" }));
    await waitFor(() => expect(within(reviewers).getAllByRole("listitem")).toHaveLength(2));
    expect(JSON.parse(writes(recorded)[1].body!)).toEqual({
      identity_ids: [REVIEWER_ID, "orchestrator"],
    });
  });

  it("keeps selections on a pending or rejected write and filters eligible extras", async () => {
    let rejectWrite: ((reply: Reply) => void) | undefined;
    const agentRole = identity({
      id: "agent-role",
      name: "Agent role",
      created_by_session_id: "conv_creator",
    });
    const retiredRole = identity({
      id: "retired-role",
      name: "Retired role",
      retired: { retired_at: 1, reason: "Paused" },
    });
    const recorded = serve({
      owned: true,
      identities: [LEAD, REVIEWER, DESIGNER, agentRole, retiredRole],
      reviewerIds: [REVIEWER_ID],
      override: (method, path) =>
        method === "PUT" && path.endsWith("/reviewer")
          ? new Promise<Reply>((resolve) => {
              rejectWrite = resolve;
            })
          : undefined,
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Routing");
    const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
    expect(await optionsOf(reviewers, "Add reviewer")).toEqual([
      "Choose a role…",
      "Lead",
      "Designer",
      "Agent role",
    ]);
    await pickOption(reviewers, "Add reviewer", "Agent role");
    await waitFor(() => expect(within(reviewers).getByRole("combobox")).toBeDisabled());
    expect(within(reviewers).getByRole("status")).toHaveTextContent("Saving reviewers…");
    expect(within(reviewers).getAllByRole("listitem")).toHaveLength(1);
    // Programmatic changes must not overlap a pending whole-list write.
    await act(async () => {
      fireEvent.pointerDown(within(reviewers).getByRole("combobox"), {
        button: 0,
        pointerType: "mouse",
      });
      expect(screen.queryByRole("listbox")).toBeNull();
    });
    expect(writes(recorded)).toHaveLength(1);
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      identity_ids: [REVIEWER_ID, "agent-role"],
    });
    await act(async () =>
      rejectWrite!([400, { error: { message: "Reviewer is no longer eligible" } }]),
    );
    await waitFor(() =>
      expect(within(reviewers).getByRole("alert")).toHaveTextContent(
        "Reviewer is no longer eligible",
      ),
    );
    expect(within(reviewers).getByRole("combobox")).not.toBeDisabled();
    expect(within(reviewers).getAllByRole("listitem")).toHaveLength(1);
    expect(writes(recorded)).toHaveLength(1);
  });

  // Match the server cap while retaining removal and the explicit owner-only empty list.
  it.each([
    { count: 1, ids: [REVIEWER_ID] },
    { count: 5, ids: [REVIEWER_ID, DESIGNER_ID, "orchestrator", "extra-a", "extra-b"] },
  ])("allows removal with $count reviewers selected", async ({ ids: initialIds }) => {
    const extras = ["extra-a", "extra-b", "extra-c"].map((id) => identity({ id, name: id }));
    const recorded = serve({
      owned: true,
      identities: [LEAD, REVIEWER, DESIGNER, ...extras],
      reviewerIds: initialIds,
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Routing");
    const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
    if (initialIds.length === 5) {
      expect(within(reviewers).getByRole("combobox")).toBeDisabled();
      expect(within(reviewers).getByRole("status")).toHaveTextContent(
        "Reviewer limit reached. Remove a reviewer before adding another.",
      );
    }
    fireEvent.click(within(reviewers).getByRole("button", { name: "Remove reviewer Reviewer" }));
    await waitFor(() =>
      expect(
        within(reviewers).queryByRole("button", { name: "Remove reviewer Reviewer" }),
      ).not.toBeInTheDocument(),
    );
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({ identity_ids: initialIds.slice(1) });
    if (initialIds.length === 1)
      expect(
        within(reviewers).getByText("No reviewer: you review changes yourself."),
      ).toBeInTheDocument();
    await waitFor(() => expect(within(reviewers).getByRole("combobox")).not.toBeDisabled());
  });

  it("offers an agent-created role as the first reviewer", async () => {
    const recorded = serve({
      owned: true,
      identities: [
        LEAD,
        identity({ id: REVIEWER_ID, name: "Agent role", created_by_session_id: "conv_creator" }),
      ],
      reviewerIds: [],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Routing");
    const reviewers = within(dialog).getByRole("group", { name: "Reviewer" });
    expect(await optionsOf(reviewers, "Add reviewer")).toContain("Agent role");
    await pickOption(reviewers, "Add reviewer", "Agent role");
    await waitFor(() =>
      expect(within(reviewers).getByText("Agent role (first)")).toBeInTheDocument(),
    );
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({ identity_ids: [REVIEWER_ID] });
  });

  it("restores a retired role for a Manager", async () => {
    const recorded = serve({
      owned: false,
      level: MANAGER,
      identities: [LEAD, { ...DESIGNER, retired: { retired_at: 1, reason: "Paused" } }],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer(retired)");
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore Designer" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(writes(recorded)[0]).toEqual({
      method: "POST",
      path: `${PROJECT}/identities/${DESIGNER_ID}/restore`,
      body: undefined,
    });
    await within(dialog).findByRole("button", { name: "Retire" });
    expect(within(dialog).queryByText("Retired: Paused")).toBeNull();
  });

  it.each([true, false])(
    "uses only known setup state for the Lead landing (first enable: %s)",
    async (firstEnable) => {
      const recorded = serve({
        owned: true,
        optedIn: false,
        projectConfig: {
          factory: firstEnable ? undefined : { enabled: false },
          host_id: "host-1",
          workspace: "/work/repo",
        },
        mandate: "",
      });
      renderOptIn(true);
      const toggle = await screen.findByRole("switch", { name: "Factory" });
      await waitFor(() => expect(toggle).toBeEnabled());
      fireEvent.click(toggle);
      await waitFor(() => {
        expect(toggle).toBeChecked();
        expect(toggle).toBeEnabled();
      });
      // The switch can settle a moment before the router shows the new page.
      await waitFor(() =>
        expect(screen.getByTestId("location").textContent).toBe(
          firstEnable ? `/c/${NEW_SESSION}` : "/",
        ),
      );
      expect(recorded.filter(({ path }) => path.includes("/identities"))).toHaveLength(1);
    },
  );

  it("uses the server opt-in rather than stale project config and enables Factory", async () => {
    const recorded = serve({
      owned: true,
      optedIn: false,
      projectConfig: {
        factory: { enabled: true },
        host_id: "host-1",
        workspace: "/work/repo",
      },
    });
    renderHome(true, true);
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    await waitFor(() => expect(toggle).not.toBeDisabled());
    expect(toggle).toHaveAttribute("aria-checked", "false");
    fireEvent.click(toggle);
    await screen.findByRole("tab", { name: "Team" });
    expect(writes(recorded)[0]).toEqual({
      method: "PUT",
      path: `${PROJECT}/factory`,
      body: JSON.stringify({ enabled: true }),
    });
  });

  it("retries a failed Factory setting load and retains its state after a rejected toggle", async () => {
    let failLoad = true;
    const recorded = serve({
      owned: true,
      override: (method, path) => {
        if (path !== `${PROJECT}/factory`) return undefined;
        if (method === "GET" && failLoad)
          return [503, { error: { message: "Settings unavailable" } }];
        if (method === "PUT") return [403, { error: { message: "Change refused" } }];
        return undefined;
      },
    });
    renderOptIn(true);
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    expect(await screen.findByRole("alert")).toHaveTextContent("Settings unavailable");
    expect(toggle).toBeDisabled();
    expect(writes(recorded)).toEqual([]);
    failLoad = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(toggle);
    expect(await screen.findByRole("alert")).toHaveTextContent("Change refused");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(toggle).toBeEnabled();
    expect(writes(recorded)).toEqual([
      { method: "PUT", path: `${PROJECT}/factory`, body: JSON.stringify({ enabled: false }) },
    ]);
  });

  it.each([false, true])(
    "keeps a confirmed Factory toggle when refresh fails (initial: %s)",
    async (enabled) => {
      let written = false;
      const recorded = serve({
        owned: true,
        optedIn: enabled,
        projectConfig: { host_id: "host-1", workspace: "/work/repo" },
        override: (method, path) => {
          if (path !== `${PROJECT}/factory`) return undefined;
          if (method === "PUT") written = true;
          if (method === "GET" && written)
            return [503, { error: { message: "Settings unavailable" } }];
          return undefined;
        },
      });
      renderOptIn(true);
      const toggle = await screen.findByRole("switch", { name: "Factory" });
      await waitFor(() => expect(toggle).toBeEnabled());
      fireEvent.click(toggle);
      expect(await screen.findByRole("alert")).toHaveTextContent("Settings unavailable");
      expect(toggle).toHaveAttribute("aria-checked", String(!enabled));
      expect(toggle).toBeDisabled();
      // Turning Factory on also starts the Lead; turning it off starts nothing.
      expect(writes(recorded)).toEqual([
        { method: "PUT", path: `${PROJECT}/factory`, body: JSON.stringify({ enabled: !enabled }) },
        ...(enabled
          ? []
          : [
              {
                method: "POST",
                path: `${PROJECT}/identities/orchestrator/session`,
                body: undefined,
              },
            ]),
      ]);
    },
  );

  it("turns Factory off without caching null as the board settings", async () => {
    serve({ owned: true });
    renderHome(true, true);
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    await waitFor(() => expect(toggle).not.toBeDisabled());
    await screen.findByRole("tab", { name: "Team" });
    fireEvent.click(toggle);
    await screen.findByTestId("sessions-board");
    expect(screen.queryByRole("tab", { name: "Team" })).toBeNull();
  });

  it("hides opt-in for shared Managers", async () => {
    serve({ owned: false, level: MANAGER });
    renderHome(true, true);
    await screen.findByRole("tab", { name: "Team" });
    expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
  });

  it("opens shared Team when runtime availability is on but the caller rollout is off", async () => {
    serve({ owned: false, level: MANAGER });
    renderHome(false, true, true);
    const dialog = await openTeam();
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
  });

  it("keeps owner opt-in hidden when only shared Factory access is available", async () => {
    const recorded = serve({ owned: true });
    await act(async () => {
      renderOptIn(false);
    });
    expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
    expect(recorded).toEqual([]);
  });

  it("makes no Factory requests with the feature off, including from settings", async () => {
    const recorded = serve({ owned: true });
    renderHome(false, true);
    await screen.findByTestId("sessions-board");
    expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Team" })).toBeNull();
    expect(recorded.filter((call) => FACTORY_ROUTE.test(call.path))).toEqual([]);
  });
});

describe("the Team's layout", () => {
  const ENGINEER = ROLE_TEMPLATES.find((template) => template.name === "Engineer")!;

  it("keeps the folded card to one row above session actions and instructions", async () => {
    serve({ owned: true, identities: [{ ...LEAD, active_session_id: LIVE_SESSION }] });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    const toggle = within(dialog).getByRole("button", { name: /^Agent & model/ });
    const card = toggle.parentElement!;
    const content = card.querySelector('[data-slot="collapsible-content"]')!;
    expect(content).toHaveAttribute("hidden");
    expect(card.children).toHaveLength(2);
    const open = within(dialog).getByRole("button", { name: "Open session" });
    const stop = within(dialog).getByRole("button", { name: "Stop session" });
    expect(open.parentElement).toBe(stop.parentElement);
    expect(open.parentElement).toHaveClass("flex", "items-center");
    expect(open.parentElement).not.toHaveClass("flex-col");
    expect(toggle.compareDocumentPosition(open) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    unfoldSettings(dialog);
    const agent = await enabledSelect(dialog, "Agent");
    expect(Array.from(card.querySelectorAll('[role="combobox"], input')).slice(0, 4)).toEqual([
      agent,
      within(card).getByRole("textbox", { name: "Model" }),
      within(card).getByRole("textbox", { name: "Effort" }),
      within(card).getByRole("combobox", { name: "Permission mode" }),
    ]);
    expect(card.querySelector("legend")).toBeNull();
    expect(card).not.toHaveTextContent("Harness:");
    expect(card).not.toHaveTextContent("Effective permission mode:");
    expect(card).not.toHaveTextContent("Only you can change these settings");
    expect(card).not.toHaveTextContent("Leave a setting empty");
    expect(agent.closest("label")!.querySelectorAll(":scope > span")).toHaveLength(1);
    expect(within(card).getByRole("textbox", { name: "Model" })).toHaveAttribute(
      "placeholder",
      "Project default",
    );
    expect(within(card).getByRole("textbox", { name: "Effort" })).toHaveAttribute(
      "placeholder",
      "Project default",
    );
    fireEvent.click(toggle);
    expect(content).toHaveAttribute("hidden");
    expect(within(card).queryByRole("textbox", { name: "Model" })).toBeNull();
    pick(dialog, "New team member");
    expect(within(dialog).getAllByText("New team member")).toHaveLength(1);
    const newCard = within(dialog).getByRole("button", { name: /^Agent & model/ });
    const instructions = within(dialog).getByRole("textbox", { name: "Instructions" });
    expect(
      newCard.compareDocumentPosition(instructions) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it.each([
    { enabled: false, harness: "claude-native", overrides: {}, cost: false, subagent: false },
    { enabled: true, harness: "genie", overrides: {}, cost: false, subagent: true },
    { enabled: true, harness: "cursor-native", overrides: {}, cost: true, subagent: false },
    { enabled: true, harness: "claude-native", overrides: {}, cost: true, subagent: false },
    { enabled: true, harness: "", overrides: {}, cost: true, subagent: false },
    {
      enabled: true,
      harness: "claude-native",
      overrides: { cost_control: "on" },
      cost: true,
      subagent: true,
    },
    { enabled: true, harness: "claude-sdk", overrides: {}, cost: true, subagent: true },
    {
      enabled: false,
      harness: "cursor-native",
      overrides: { cost_control: "off", subagent_routing: "on" },
      cost: true,
      subagent: true,
    },
  ])(
    "gates each routing control by server, harness and saved value: %j",
    async ({ enabled, harness, overrides, cost, subagent }) => {
      const recorded = serve({
        owned: true,
        identities: [
          {
            ...DESIGNER,
            effective_harness: harness,
            effective_permission_mode: harness === "claude-native" ? "auto" : "approve-for-me",
            session_overrides: overrides,
          },
        ],
      });
      renderHome(true, false, true, enabled);
      const dialog = await openTeam();
      pick(dialog, "Designer");
      await enabledSelect(dialog, "Agent");
      expect(Boolean(within(dialog).queryByRole("combobox", { name: "Cost control" }))).toBe(cost);
      expect(Boolean(within(dialog).queryByRole("combobox", { name: "Subagent routing" }))).toBe(
        subagent,
      );
      for (const label of ["Cost control", "Subagent routing"]) {
        const field = within(dialog).queryByRole("combobox", { name: label })?.closest("label");
        if (field) {
          if (enabled) expect(field).not.toHaveTextContent("No effect on this server");
          else expect(field).toHaveTextContent("No effect on this server");
        }
      }
      if (cost) expect(dialog).toHaveTextContent("Picks a cheaper model per turn.");
      if (subagent)
        expect(dialog).toHaveTextContent("Sends the agent’s sub-agent spawns to cheaper models.");
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
        target: { value: "high" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { ...overrides, effort: "high" },
      });
    },
  );

  it.each([
    { owner: true, creatorControls: undefined },
    { owner: false, creatorControls: false },
    { owner: false, creatorControls: true },
  ])(
    "uses visible Cost control for routing eligibility without saving project defaults (owner: %s)",
    async ({ owner, creatorControls }) => {
      const fullControls = creatorControls ?? owner;
      const recorded = serve({
        owned: owner,
        creatorControls,
        level: MANAGER,
        projectConfig: { harness: "claude-native", cost_control: "on" },
        identities: [{ ...DESIGNER, effective_harness: "claude-native" }],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      const cost = await within(dialog).findByRole("combobox", { name: "Cost control" });
      expect(cost).toHaveTextContent("Project default");
      if (fullControls) {
        expect(
          await within(dialog).findByRole("combobox", { name: "Subagent routing" }),
        ).toHaveTextContent("Project default");
      } else {
        expect(within(dialog).queryByRole("combobox", { name: "Subagent routing" })).toBeNull();
        expect(dialog).toHaveTextContent(
          "Project defaults are hidden. Subagent routing may require Cost control to be on for this role. Saved routing settings can always be cleared.",
        );
        await pickOption(dialog, "Cost control", "On");
        expect(
          within(dialog).getByRole("combobox", { name: "Subagent routing" }),
        ).toHaveTextContent("Project default");
      }
      await pickOption(dialog, "Cost control", "Off");
      expect(within(dialog).queryByRole("combobox", { name: "Subagent routing" })).toBeNull();
      await pickOption(dialog, "Cost control", fullControls ? "Project default" : "On");
      await pickOption(dialog, "Subagent routing", "Off");
      if (!fullControls) {
        await pickOption(dialog, "Cost control", "Project default");
        expect(
          within(dialog).getByRole("combobox", { name: "Subagent routing" }),
        ).toHaveTextContent("Off");
      }
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: { subagent_routing: "off" },
      });
      expect(
        recorded.filter((call) => call.method === "GET" && call.path === PROJECT),
      ).toHaveLength(creatorControls && !owner ? 2 : 1);
      if (!fullControls)
        expect(recorded.some((call) => call.path.startsWith("/v1/agents"))).toBe(false);
    },
  );

  it("clears draft routing while Cost control inherits a hidden project default", async () => {
    const recorded = serve({
      owned: false,
      level: MANAGER,
      projectConfig: { harness: "claude-native", cost_control: "on" },
      identities: [{ ...DESIGNER, effective_harness: "claude-native" }],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    await pickOption(dialog, "Cost control", "On");
    await pickOption(dialog, "Subagent routing", "Off");
    await pickOption(dialog, "Cost control", "Project default");
    expect(within(dialog).getByRole("combobox", { name: "Subagent routing" })).toHaveTextContent(
      "Off",
    );
    await pickOption(dialog, "Subagent routing", "Project default");
    expect(within(dialog).queryByRole("combobox", { name: "Subagent routing" })).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(writes(recorded)).toEqual([]);
  });

  it.each([
    { enabled: false, harness: "claude-native", shown: false },
    { enabled: true, harness: "genie", shown: false },
    { enabled: true, harness: "claude-sdk", shown: true },
  ])(
    "shows the Manager routing hint only when available: %j",
    async ({ enabled, harness, shown }) => {
      serve({
        owned: false,
        level: MANAGER,
        identities: [{ ...DESIGNER, effective_harness: harness }],
      });
      renderHome(true, false, true, enabled);
      const dialog = await openTeam();
      pick(dialog, "Designer");
      expect(dialog).toHaveTextContent("Project defaults are hidden.");
      expect(dialog).toHaveTextContent("Saved routing settings can always be cleared.");
      const sentence = "Subagent routing may require Cost control to be on for this role.";
      if (shown) expect(dialog).toHaveTextContent(sentence);
      else expect(dialog).not.toHaveTextContent(sentence);
    },
  );

  it.each([
    { enabled: true, subagentSaved: true },
    { enabled: false, subagentSaved: true },
    { enabled: true, subagentSaved: false },
  ])(
    "lets a Manager change or clear routing without a concrete harness: %j",
    async ({ enabled, subagentSaved }) => {
      const recorded = serve({
        owned: false,
        level: MANAGER,
        identities: [
          {
            ...DESIGNER,
            effective_harness: null,
            session_overrides: {
              ...(subagentSaved && { cost_control: "on", subagent_routing: "on" }),
            },
          },
        ],
      });
      renderHome(true, false, true, enabled);
      const dialog = await openTeam();
      pick(dialog, "Designer");
      const sentence = "Subagent routing may require Cost control to be on for this role.";
      if (enabled) expect(dialog).toHaveTextContent(sentence);
      else expect(dialog).not.toHaveTextContent(sentence);
      expect(within(dialog).getByRole("combobox", { name: "Cost control" })).toHaveTextContent(
        subagentSaved ? "On" : "Project default",
      );
      if (!subagentSaved) {
        await pickOption(dialog, "Cost control", "On");
        expect(
          within(dialog).getByRole("combobox", { name: "Subagent routing" }),
        ).toHaveTextContent("Project default");
      }
      await pickOption(dialog, "Subagent routing", enabled ? "Off" : "Project default");
      await pickOption(dialog, "Cost control", enabled ? "Off" : "Project default");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));
      expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
        session_overrides: enabled ? { cost_control: "off", subagent_routing: "off" } : {},
      });
      expect(recorded.some((call) => call.path.startsWith("/v1/agents"))).toBe(false);
    },
  );

  it.each([{}, { harness: "codex-native", permission_mode: "read-only" }])(
    "shows resolved role defaults in closed triggers with project config %j",
    async (projectConfig) => {
      serve({
        owned: true,
        projectConfig,
        identities: [
          {
            ...DESIGNER,
            effective_harness: "claude-native",
            effective_permission_mode: "plan",
            available_permission_modes: ["default", "plan", "acceptEdits", "auto"],
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      const agent = await enabledSelect(dialog, "Agent");
      const mode = await enabledSelect(dialog, "Permission mode");
      for (const [trigger, text] of [
        [agent, "Project default (Claude Code)"],
        [mode, "Project default (Plan)"],
      ] as const) {
        expect(trigger).toHaveAttribute("aria-expanded", "false");
        expect(trigger.textContent).toBe(text);
      }
    },
  );

  it.each([{}, { agent_id: "ag_claude" }])(
    "names the project agent in the inherit option when the role has its own agent: %j",
    async (projectConfig) => {
      serve({
        owned: true,
        projectConfig,
        override: (_, path) =>
          path === "/v1/agents"
            ? [
                200,
                {
                  data: [
                    ...AGENTS,
                    {
                      id: "ag_custom",
                      name: "custom agent",
                      harness: "claude-native",
                      builtin: true,
                    },
                  ],
                },
              ]
            : undefined,
        identities: [
          {
            ...DESIGNER,
            agent_id: "ag_custom",
            session_overrides: { harness: "codex-native" },
            owner_set: ["agent_id"],
            effective_harness: "codex-native",
            effective_permission_mode: "approve-for-me",
            available_permission_modes: ["read-only", "approve-for-me"],
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      const agent = await enabledSelect(dialog, "Agent");
      expect(agent).toHaveAttribute("aria-expanded", "false");
      expect(agent.textContent).toBe("Custom agent");
      expect(dialog).toHaveTextContent("Effective harness: Codex");
      const options = await optionsOf(dialog, "Agent");
      expect(options).toContain(
        "agent_id" in projectConfig ? "Project default (Claude Code)" : "Project default",
      );
      expect(options).not.toContain("Project default (Codex)");
    },
  );

  it.each([undefined, "auto", "plan"])(
    "names the project mode in the inherit option when the role has an explicit mode (project: %s)",
    async (projectMode) => {
      serve({
        owned: true,
        projectConfig: { harness: "claude-native", permission_mode: projectMode },
        identities: [
          {
            ...DESIGNER,
            owner_set: ["permission_mode"],
            session_overrides: { permission_mode: "plan" },
            saved_permission_mode: "plan",
            effective_harness: "claude-native",
            effective_permission_mode: "plan",
            available_permission_modes: ["default", "plan", "acceptEdits", "auto"],
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      const mode = await enabledSelect(dialog, "Permission mode");
      expect(mode).toHaveAttribute("aria-expanded", "false");
      expect(mode.textContent).toBe("Plan");
      const options = await optionsOf(dialog, "Permission mode");
      expect(options).toContain(
        projectMode === "plan"
          ? "Project default (Plan)"
          : projectMode === "auto"
            ? "Project default (Auto)"
            : "Project default",
      );
      if (projectMode !== "plan") expect(options).not.toContain("Project default (Plan)");
    },
  );

  it.each([
    { owner: false, explicit: false },
    { owner: false, explicit: true },
    { owner: true, explicit: false },
    { owner: true, explicit: true },
  ])(
    "shows inherited defaults in owner selects and preserves Manager read-only values: %j",
    async ({ owner, explicit }) => {
      serve({
        owned: owner,
        level: MANAGER,
        projectConfig: { harness: "codex-native", permission_mode: "read-only" },
        identities: [
          {
            ...DESIGNER,
            agent_id: null,
            saved_permission_mode: explicit ? "approve-for-me" : null,
            effective_harness: "codex-native",
            effective_permission_mode: explicit ? "approve-for-me" : "read-only",
            available_permission_modes: ["read-only", "approve-for-me"],
            session_overrides: explicit ? { permission_mode: "approve-for-me" } : {},
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      if (owner) await enabledSelect(dialog, "Permission mode");
      if (!owner) {
        expect(dialog).toHaveTextContent(
          explicit ? "Set for this role" : "Project default (Codex, Read Only)",
        );
      }
      if (owner) {
        const mode = await enabledSelect(dialog, "Permission mode");
        expect(mode).toHaveTextContent(explicit ? "Approve for me" : "Project default (Read Only)");
        expect(mode.closest("label")!.querySelectorAll(":scope > span")).toHaveLength(1);
        expect(dialog).not.toHaveTextContent("Set for this role");
        expect(await enabledSelect(dialog, "Agent")).toHaveTextContent("Project default (Codex)");
        if (explicit) {
          await pickOption(dialog, "Permission mode", "Project default (Read Only)");
          expect(mode).toHaveTextContent("Project default (Read Only)");
        }
      } else {
        expect(dialog).toHaveTextContent("Available modes: Read Only, Approve for me");
        expect(within(dialog).queryByRole("combobox", { name: "Permission mode" })).toBeNull();
      }
    },
  );

  it.each([null, "auto", "codex-native"])(
    "explains an empty permission vocabulary for harness %s",
    async (harness) => {
      serve({
        owned: false,
        level: MANAGER,
        identities: [
          {
            ...DESIGNER,
            saved_permission_mode: null,
            effective_harness: harness,
            effective_permission_mode: null,
            available_permission_modes: [],
          },
        ],
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Designer");
      expect(dialog).toHaveTextContent(
        `Available modes: ${harness === "codex-native" ? "None" : "Decided when the session starts"}`,
      );
      expect(within(dialog).queryByRole("combobox", { name: "Permission mode" })).toBeNull();
    },
  );

  it("creates a member from a template with custom settings", async () => {
    const recorded = serve({ owned: true });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    const nav = within(dialog).getByRole("navigation", { name: "Team" });
    const entries = ["New team member", "Lead", "Reviewer", "Designer", "Routing"];
    const buttons = within(nav).getAllByRole("button");
    expect(buttons).toHaveLength(entries.length);
    entries.forEach((name, index) => expect(buttons[index]).toHaveAccessibleName(name));

    // The Team opens on the Lead: its charter, and its settings folded away.
    expect(within(dialog).getByText("Built-in coordinator · can’t be renamed")).toBeInTheDocument();
    expect(within(dialog).queryByRole("textbox", { name: "Name" })).toBeNull();
    expect(within(dialog).getByRole("textbox", { name: "Charter" })).toHaveValue(LEAD.instructions);
    expect(
      within(dialog).getByText(/Changes apply from the Lead’s next session/),
    ).toBeInTheDocument();
    const leadSettings = within(dialog).getByRole("button", { name: /^Agent & model/ });
    expect(leadSettings).toHaveTextContent("Project defaults");
    expect(leadSettings).toHaveAttribute("aria-expanded", "false");
    expect(within(dialog).queryByRole("textbox", { name: "Model" })).toBeNull();

    // A template fills in the name and instructions; editing the name leaves the template.
    fireEvent.click(within(nav).getByRole("button", { name: "New team member" }));
    const templates = within(dialog).getByRole("group", { name: "Start from a role (optional)" });
    expect(
      within(templates)
        .getAllByRole("button")
        .map((chip) => chip.textContent),
    ).toEqual(["Blank", "Reviewer", "Designer", "PM", "Engineer"]);
    fireEvent.click(within(templates).getByRole("button", { name: "Engineer" }));
    expect(within(templates).getByRole("button", { name: "Engineer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Engineer");
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      ENGINEER.instructions,
    );
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Builder" },
    });
    expect(within(templates).getByRole("button", { name: "Engineer" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    unfoldSettings(dialog);
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
      target: { value: "local-model" },
    });
    expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveTextContent(
      "Custom",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Add member" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(writes(recorded)[0].path).toBe(`${PROJECT}/identities`);
    // Model goes in the session overrides, as the server's identity routes require.
    expect(JSON.parse(writes(recorded)[0].body!)).toEqual({
      name: "Builder",
      instructions: ENGINEER.instructions,
      session_overrides: { model: "local-model" },
    });

    const name = await within(dialog).findByRole("textbox", { name: "Name" });
    expect(name).toHaveValue("Builder");
    expect(within(dialog).getByText("Team member")).toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "Builder" })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });

  it("renames a member in place", async () => {
    const recorded = serve({
      owned: true,
      identities: [
        LEAD,
        REVIEWER,
        DESIGNER,
        identity({
          id: CREATED_ID,
          name: "Builder",
          instructions: ENGINEER.instructions,
          session_overrides: { model: "local-model" },
        }),
      ],
    });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    const nav = within(dialog).getByRole("navigation", { name: "Team" });
    fireEvent.click(within(nav).getByRole("button", { name: "Builder" }));
    const name = await within(dialog).findByRole("textbox", { name: "Name" });
    expect(name).toHaveValue("Builder");
    expect(within(dialog).getByText("Team member")).toBeInTheDocument();
    fireEvent.change(name, { target: { value: "Build engineer" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(writes(recorded)[0]).toEqual({
      method: "PATCH",
      path: `${PROJECT}/identities/${CREATED_ID}`,
      body: JSON.stringify({ name: "Build engineer" }),
    });
    expect(await within(dialog).findByText(SNAPSHOT_NOTE)).toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "Build engineer" })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });

  it("retires and restores a member in place and routes to it", async () => {
    const recorded = serve({
      owned: true,
      identities: [
        LEAD,
        REVIEWER,
        DESIGNER,
        identity({
          id: CREATED_ID,
          name: "Build engineer",
          instructions: ENGINEER.instructions,
          session_overrides: { model: "local-model" },
        }),
      ],
    });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    const nav = within(dialog).getByRole("navigation", { name: "Team" });
    fireEvent.click(within(nav).getByRole("button", { name: "Build engineer" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Retire" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Why retire this role" }), {
      target: { value: "Paused" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Retire Build engineer" }));
    const retired = await within(nav).findByRole("group", { name: "Retired" });
    expect(within(retired).getByRole("button", { name: "Build engineer(retired)" })).toBeVisible();
    expect(within(dialog).getByText("Retired: Paused")).toBeInTheDocument();
    // Restore lives in the Retired group only, not again in the role's pane.
    expect(within(dialog).getAllByRole("button", { name: /^Restore/ })).toHaveLength(1);
    fireEvent.click(within(retired).getByRole("button", { name: "Restore Build engineer" }));
    await waitFor(() => expect(within(nav).queryByRole("group", { name: "Retired" })).toBeNull());
    expect(writes(recorded)).toEqual([
      {
        method: "POST",
        path: `${PROJECT}/identities/${CREATED_ID}/retire`,
        body: JSON.stringify({ reason: "Paused" }),
      },
      { method: "POST", path: `${PROJECT}/identities/${CREATED_ID}/restore`, body: undefined },
    ]);
    expect(within(nav).getByRole("button", { name: "Build engineer" })).toBeInTheDocument();

    fireEvent.click(within(nav).getByRole("button", { name: "Routing" }));
    const routing = within(dialog).getByRole("region", { name: "Routing" });
    await pickOption(routing, "Receives routed events", "Build engineer");
    await waitFor(() =>
      expect(writes(recorded).at(-1)).toEqual({
        method: "PUT",
        path: `${PROJECT}/factory/router`,
        body: JSON.stringify({ identity_id: CREATED_ID }),
      }),
    );
    await waitFor(() =>
      expect(
        within(routing).getByRole("combobox", { name: "Receives routed events" }),
      ).toHaveTextContent("Build engineer"),
    );
  });

  it.each([
    { label: "Viewer", level: VIEWER, manages: false },
    { label: "Manager", level: MANAGER, manages: true },
  ])("shows a shared $label the Retired group and Routing", async ({ level, manages }) => {
    const recorded = serve({
      owned: false,
      level,
      identities: [LEAD, REVIEWER, { ...DESIGNER, retired: { retired_at: 1, reason: "Paused" } }],
    });
    renderHome();
    const dialog = await openTeam();
    const nav = within(dialog).getByRole("navigation", { name: "Team" });
    const retired = within(nav).getByRole("group", { name: "Retired" });
    expect(within(retired).getByRole("button", { name: "Designer(retired)" })).toHaveAttribute(
      "title",
      "Paused",
    );
    expect(within(nav).queryAllByRole("button", { name: "New team member" })).toHaveLength(
      manages ? 1 : 0,
    );
    pick(dialog, "Routing");
    expect(within(dialog).getByRole("combobox", { name: "Receives routed events" })).toHaveProperty(
      "disabled",
      !manages,
    );
    if (!manages) {
      expect(within(retired).queryByRole("button", { name: "Restore Designer" })).toBeNull();
      expect(writes(recorded)).toEqual([]);
      return;
    }
    fireEvent.click(within(retired).getByRole("button", { name: "Restore Designer" }));
    await waitFor(() => expect(within(nav).queryByRole("group", { name: "Retired" })).toBeNull());
    expect(writes(recorded)).toEqual([
      { method: "POST", path: `${PROJECT}/identities/${DESIGNER_ID}/restore`, body: undefined },
    ]);
  });

  it("calls a role's settings Project defaults once its owner clears the agent", async () => {
    serve({
      owned: true,
      identities: [LEAD, { ...DESIGNER, agent_id: "ag_codex", owner_set: ["agent_id"] }],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    const fold = within(dialog).getByRole("button", { name: /^Agent & model/ });
    expect(fold).toHaveTextContent("Custom");
    await pickOption(dialog, "Agent", "Project default");
    expect(fold).toHaveTextContent("Project defaults");
  });

  it("calls a role Project defaults when the project copied its agent from the default", async () => {
    serve({
      owned: true,
      projectConfig: { harness: "claude-native", permission_mode: "plan" },
      identities: [
        LEAD,
        { ...DESIGNER, agent_id: "ag_role", agent_is_role_copy: true, owner_set: ["agent_id"] },
      ],
    });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    fireEvent.click(
      within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Designer" }),
    );
    const fold = within(dialog).getByRole("button", { name: /^Agent & model/ });
    // The project's own copy is no choice: it reads as the default it came from.
    expect(fold).toHaveTextContent("Project defaults");
    unfoldSettings(dialog);
    expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent(
      "Project default (Plan)",
    );
    await pickOption(dialog, "Agent", "Codex");
    expect(await enabledSelect(dialog, "Permission mode")).toHaveTextContent("Project default");
    expect(fold).toHaveTextContent("Custom");
  });

  it.each([false, true])(
    "calls a role Custom for a Manager when its owner set the agent, except for a project copy (%s)",
    async (roleCopy) => {
      serve({
        owned: false,
        level: MANAGER,
        identities: [
          LEAD,
          {
            ...DESIGNER,
            agent_id: roleCopy ? "ag_role" : null,
            agent_is_role_copy: roleCopy,
            owner_set: ["agent_id"],
            saved_permission_mode: null,
            effective_harness: "claude-native",
            effective_permission_mode: "plan",
            available_permission_modes: ["default", "plan", "auto"],
          },
        ],
      });
      renderHome();
      const dialog = await openTeam({ unfold: false });
      expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveTextContent(
        "Project defaults",
      );
      fireEvent.click(
        within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Designer" }),
      );
      expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveTextContent(
        roleCopy ? "Project defaults" : "Custom",
      );
      unfoldSettings(dialog);
      expect(within(dialog).getByRole("button", { name: /^Agent & model/ })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      if (roleCopy) {
        expect(dialog).toHaveTextContent("Project default (Claude Code, Plan)");
        expect(dialog).not.toHaveTextContent("Set for this role");
        expect(dialog).not.toHaveTextContent("Set by owner: Agent");
      } else {
        expect(within(dialog).getByText("Set for this role", { exact: true })).toBeInTheDocument();
        expect(dialog).toHaveTextContent("Set by owner: Agent");
      }
      expect(dialog).toHaveTextContent("Available modes: Manual, Plan, Auto");
    },
  );

  it("counts instructions in the server's bytes once trimmed, and won't save past the limit", async () => {
    serve({ owned: true });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    const field = within(dialog).getByRole("textbox", { name: "Instructions" });
    // The identity routes also cap the untrimmed text at 8,000 characters.
    expect(field).toHaveAttribute("maxLength", "8000");
    fireEvent.change(field, { target: { value: "x".repeat(6_000) } });
    expect(within(dialog).queryByTestId("factory-team-instructions-size")).toBeNull();
    // Surrounding space doesn't count, as the server trims it: 8,004 bytes as typed.
    fireEvent.change(field, { target: { value: `    ${"é".repeat(3_998)}    ` } });
    expect(within(dialog).getByTestId("factory-team-instructions-size")).toHaveTextContent(
      "7,996 / 8,000 bytes",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.change(field, { target: { value: "x".repeat(8_000) } });
    expect(within(dialog).getByTestId("factory-team-instructions-size")).toHaveTextContent(
      "8,000 / 8,000 bytes",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    // The server strips as Python does: a leading U+0085 (2 bytes) goes, a trailing BOM stays.
    fireEvent.change(field, { target: { value: `\u0085${"x".repeat(7_999)}` } });
    expect(within(dialog).getByTestId("factory-team-instructions-size")).toHaveTextContent(
      "7,999 / 8,000 bytes",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.change(field, { target: { value: `${"x".repeat(7_999)}\uFEFF` } });
    expect(within(dialog).getByTestId("factory-team-instructions-size")).toHaveTextContent(
      "8,002 / 8,000 bytes",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    // jsdom skips maxLength, which stands in for text past the routes' character cap.
    fireEvent.change(field, { target: { value: `${"x".repeat(7_990)}${" ".repeat(20)}` } });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    // Each "é" takes two bytes.
    fireEvent.change(field, { target: { value: "é".repeat(4_001) } });
    expect(within(dialog).getByTestId("factory-team-instructions-size")).toHaveTextContent(
      "8,002 / 8,000 bytes. Shorten it to save.",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("won't create a member whose instructions are past the limit", async () => {
    const recorded = serve({ owned: true });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "New team member");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Writer" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "é".repeat(4_001) },
    });
    const add = within(dialog).getByRole("button", { name: "Add member" });
    expect(add).toBeDisabled();
    fireEvent.submit(add.closest("form")!);
    expect(writes(recorded)).toEqual([]);
  });

  // Reopening Routing must keep each standard picker locked until its HTTP write settles.
  it.each(
    [
      { kind: "router", label: "Receives routed events", ordered: false },
      { kind: "reviewer", label: "Reviewer", ordered: false },
      { kind: "ordered reviewers", label: "Add reviewer", ordered: true },
    ].flatMap((routing) => [
      { ...routing, fails: false },
      { ...routing, fails: true },
    ]),
  )(
    "keeps a $kind write locked, and its failure shown, across a visit elsewhere (fails: $fails)",
    async ({ label, ordered, fails }) => {
      let finishWrite = () => {};
      const pendingWrite = new Promise<void>((resolve) => {
        finishWrite = resolve;
      });
      const recorded = serve({
        owned: true,
        ...(ordered && { reviewerIds: [] }),
        override: async (method) => {
          if (method !== "PUT") return undefined;
          await pendingWrite;
          return fails ? [503, { error: { message: "Routing unavailable" } }] : undefined;
        },
      });
      renderHome();
      const dialog = await openTeam();
      pick(dialog, "Routing");
      await pickOption(dialog, label, "Designer");
      await waitFor(() => expect(writes(recorded)).toHaveLength(1));

      pick(dialog, "Lead");
      pick(dialog, "Routing");
      const select = within(dialog).getByRole("combobox", { name: label });
      expect(select).toBeDisabled();
      fireEvent.pointerDown(select, { button: 0, pointerType: "mouse" });
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(writes(recorded)).toHaveLength(1);
      // The write settles while another entry is open.
      pick(dialog, "Lead");
      await act(async () => finishWrite());
      pick(dialog, "Routing");
      await waitFor(() =>
        expect(within(dialog).getByRole("combobox", { name: label })).toBeEnabled(),
      );
      if (fails) {
        const routing = within(dialog).getByRole("region", { name: "Routing" });
        expect(within(routing).getByRole("alert")).toHaveTextContent("Routing unavailable");
      }
      expect(writes(recorded)).toHaveLength(1);
    },
  );

  it("keeps an unsaved Charter while Routing is open", async () => {
    const recorded = serve({ owned: true });
    renderHome();
    const dialog = await openTeam();
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Charter" }), {
      target: { value: "Draft charter" },
    });
    pick(dialog, "Routing");
    expect(within(dialog).queryByRole("textbox", { name: "Charter" })).toBeNull();
    pick(dialog, "Lead");
    expect(within(dialog).getByRole("textbox", { name: "Charter" })).toHaveValue("Draft charter");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    expect(writes(recorded)).toEqual([]);
  });

  it("keeps an unfinished new member while Routing is open", async () => {
    const recorded = serve({ owned: true });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "New team member");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Builder" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Build what's planned." },
    });
    pick(dialog, "Routing");
    expect(within(dialog).queryByRole("textbox", { name: "Name" })).toBeNull();
    pick(dialog, "New team member");
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("Builder");
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue(
      "Build what's planned.",
    );
    expect(writes(recorded)).toEqual([]);
  });

  it("keeps Routing open when a delayed member creation finishes", async () => {
    let finishCreate: () => void = () => undefined;
    const pendingCreate = new Promise<void>((resolve) => {
      finishCreate = resolve;
    });
    const recorded = serve({
      owned: true,
      override: async (method, path) => {
        if (method === "POST" && path === `${PROJECT}/identities`) await pendingCreate;
        return undefined;
      },
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "New team member");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Builder" },
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Instructions" }), {
      target: { value: "Build what's planned." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add member" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));

    pick(dialog, "Routing");
    await act(async () => {
      finishCreate();
      await pendingCreate;
    });
    await waitFor(() =>
      expect(within(dialog).queryByRole("button", { name: "Add member", hidden: true })).toBeNull(),
    );

    expect(within(dialog).getByRole("heading", { name: "Routing" })).toBeVisible();
    expect(
      within(within(dialog).getByRole("navigation")).getByRole("button", { name: "Builder" }),
    ).toBeVisible();
    pick(dialog, "New team member");
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue("");
    expect(within(dialog).getByRole("textbox", { name: "Instructions" })).toHaveValue("");
    expect(within(dialog).getByRole("button", { name: "Add member" })).toBeDisabled();
  });

  it("says why Save is off while the settings that block it are folded away", async () => {
    const unsafeMode = [...APPROVAL_SKIPPING_MODES][0];
    serve({
      owned: true,
      identities: [
        LEAD,
        { ...DESIGNER, session_overrides: { permission_mode: unsafeMode, model: "local-model" } },
      ],
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
      target: { value: "another-model" },
    });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Agent & model/ }));
    expect(within(dialog).queryByRole("textbox", { name: "Model" })).toBeNull();
    expect(dialog).toHaveTextContent(
      "Choose a supported permission mode under Agent & model to save these settings.",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  });
});

it.each([
  { creatorControls: true, betaAvailable: false },
  { creatorControls: false, betaAvailable: false },
  { creatorControls: true, betaAvailable: true },
  { creatorControls: false, betaAvailable: true },
])(
  "uses creator controls when a Manager chooses a new role's agent ($creatorControls, beta $betaAvailable)",
  async ({ creatorControls, betaAvailable }) => {
    const recorded = serve({ owned: false, creatorControls, betaAvailable, level: MANAGER });
    renderHome();
    const dialog = await openTeam({ unfold: false });
    fireEvent.click(
      within(within(dialog).getByRole("navigation", { name: "Team" })).getByRole("button", {
        name: "New team member",
      }),
    );
    unfoldSettings(dialog);
    if (!creatorControls) {
      expect(within(dialog).queryByRole("combobox", { name: "Agent" })).toBeNull();
      return;
    }
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Name" }), {
      target: { value: "Builder" },
    });
    await pickOption(dialog, "Agent", "Codex");
    await pickOption(dialog, "Permission mode", "Read Only");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add member" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toMatchObject({
      agent_id: "ag_codex",
      session_overrides: { permission_mode: "read-only" },
    });
  },
);

it.each([false, true])(
  "round-trips a Manager creator's settings and placement (redacted: %s)",
  async (redacted) => {
    const overrides = {
      harness: "codex-native",
      permission_mode: "approve-for-me",
      terminal_launch_args: ["--verbose"],
      host_id: "example-host",
      workspace: "/work/example",
      base_branch: "main",
      use_worktree: true,
      mcp_services: ["example"],
      effort: "medium",
    };
    const nextPlacement = {
      host_id: "project-host",
      workspace: "/work/project",
      base_branch: "release",
      use_worktree: false,
    };
    let placed = false;
    const path = `${PROJECT}/factory/identities/${DESIGNER_ID}/placement`;
    const expected = {
      host_id: overrides.host_id,
      workspace: overrides.workspace,
      base_branch: overrides.base_branch,
      use_worktree: overrides.use_worktree,
      agent_id: PLACED.agent_id,
    };
    let stored: Record<string, unknown> = { ...overrides };
    const role = () => ({
      ...PLACED,
      agent_id: redacted ? undefined : PLACED.agent_id,
      session_overrides: redacted ? { effort: stored.effort } : stored,
    });
    const recorded = serve({
      owned: false,
      creatorControls: true,
      level: MANAGER,
      identities: [LEAD, role()],
      override(method, url, body) {
        if (url === `${PROJECT}/identities` && method === "GET")
          return [200, { data: [LEAD, role()], next_cursor: null }];
        if (url === `${PROJECT}/identities/${DESIGNER_ID}` && method === "PATCH") {
          const change = (body as { session_overrides: Record<string, unknown> }).session_overrides;
          stored = Object.fromEntries(
            Object.entries({ ...stored, ...change }).filter(([, value]) => value !== null),
          );
          return [200, role()];
        }
        if (url !== path) return;
        if (method === "PUT") {
          placed = true;
          stored = { ...stored, ...nextPlacement };
          return [200, { ...expected, ...nextPlacement }];
        }
        return [
          200,
          {
            ...(placed ? nextPlacement : overrides),
            host_name: placed ? "Project computer" : "Original computer",
            expected,
            unavailable: {},
            can_edit: ["placement", "agent"],
            choices: {
              placement: [{ choice: { from: "project" }, label: "Use the project's settings" }],
              agent: [],
            },
          },
        ];
      },
    });
    renderHome();
    const dialog = await openTeam();
    pick(dialog, "Designer");
    if (!redacted) await enabledSelect(dialog, "Agent");
    const placement = await within(dialog).findByRole("region", { name: "Role placement" });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
      target: { value: "high" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(1));
    expect(JSON.parse(writes(recorded)[0].body!)).toMatchObject({
      session_overrides: redacted ? { effort: "high" } : { ...overrides, effort: "high" },
    });
    await within(dialog).findByTestId("factory-team-saved");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Effort" }), {
      target: { value: "low" },
    });
    fireEvent.change(within(placement).getByRole("combobox", { name: "Role placement" }), {
      target: { value: "0" },
    });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    const beforePlacement = writes(recorded).length;
    fireEvent.submit(within(dialog).getByRole("button", { name: "Save" }).closest("form")!);
    expect(writes(recorded)).toHaveLength(beforePlacement);
    fireEvent.click(within(placement).getByRole("button", { name: "Save placement and agent" }));
    await within(placement).findByText("/work/project");
    expect(within(placement).getByText("Project computer")).toBeInTheDocument();
    expect(within(placement).getByText("release")).toBeInTheDocument();
    expect(within(placement).getByText("Not enabled")).toBeInTheDocument();
    expect(JSON.parse(writes(recorded)[beforePlacement].body!)).toEqual({
      placement: { from: "project" },
      expected,
    });
    expect(within(dialog).getByRole("textbox", { name: "Effort" })).toHaveValue("low");
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled());
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes(recorded)).toHaveLength(beforePlacement + 2));
    expect(JSON.parse(writes(recorded).at(-1)!.body!)).toEqual({
      session_overrides: redacted
        ? { effort: "low" }
        : { ...overrides, ...nextPlacement, effort: "low" },
    });
    if (!redacted) {
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled(),
      );
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove host_id" }));
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded)).toHaveLength(beforePlacement + 3));
      expect(JSON.parse(writes(recorded).at(-1)!.body!)).toMatchObject({
        session_overrides: { ...overrides, ...nextPlacement, effort: "low", host_id: null },
      });
    }
  },
);

it.each([
  { owned: false, creatorControls: true, allowed: true },
  { owned: false, creatorControls: false, allowed: false },
  { owned: true, creatorControls: undefined, allowed: true },
  { owned: false, creatorControls: undefined, allowed: false },
])(
  "gates board project settings with creator controls ($owned, $creatorControls)",
  async ({ owned, creatorControls, allowed }) => {
    serve({ owned, creatorControls, level: MANAGER, betaAvailable: true });
    renderHome();
    fireEvent.click(await screen.findByRole("link", { name: "Config" }));
    fireEvent.click(await screen.findByRole("link", { name: "Advanced" }));
    const button = screen.queryByRole("button", { name: "Session defaults" });
    if (!allowed) {
      expect(button).toBeNull();
      return;
    }
    fireEvent.click(button!);
    expect(await screen.findByRole("dialog", { name: "Project settings" })).toBeInTheDocument();
  },
);

it("keeps a non-owner creator's runtime values while refetching a redacted model save", async () => {
  const overrides = {
    permission_mode: "approve-for-me",
    workspace: "/work/example",
    model: "old-model",
  };
  const role = { ...PLACED, session_overrides: overrides };
  let saved = false;
  let refreshing = false;
  let release = () => {};
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  serve({
    owned: false,
    creatorControls: true,
    level: MANAGER,
    identities: [LEAD, role],
    override: async (method, path, body) => {
      if (method === "PATCH" && path === `${PROJECT}/identities/${DESIGNER_ID}`) {
        expect(body).toEqual({ session_overrides: { ...overrides, model: "new-model" } });
        saved = true;
        return [200, { ...role, agent_id: undefined, session_overrides: { model: "new-model" } }];
      }
      if (method === "GET" && path === `${PROJECT}/identities` && saved) {
        refreshing = true;
        await pending;
        return [
          200,
          {
            data: [
              LEAD,
              {
                ...role,
                session_overrides: {
                  ...overrides,
                  model: "new-model",
                  workspace: "/work/refetched",
                },
              },
            ],
            next_cursor: null,
            lead_session_controls: true,
          },
        ];
      }
      return undefined;
    },
  });
  renderHome();
  const dialog = await openTeam();
  pick(dialog, "Designer");
  await enabledSelect(dialog, "Agent");
  fireEvent.change(within(dialog).getByRole("textbox", { name: "Model" }), {
    target: { value: "new-model" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  try {
    await waitFor(() => expect(refreshing).toBe(true));
    expect(within(dialog).getByRole("combobox", { name: "Agent" })).toHaveTextContent("Codex");
    expect(dialog).toHaveTextContent("/work/example");
  } finally {
    release();
  }
  await within(dialog).findByTestId("factory-team-saved");
  expect(within(dialog).getByRole("combobox", { name: "Agent" })).toHaveTextContent("Codex");
  await waitFor(() => expect(dialog).toHaveTextContent("/work/refetched"));
  expect(within(dialog).getByRole("textbox", { name: "Model" })).toHaveValue("new-model");
});
