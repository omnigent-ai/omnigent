// Guards the chat's team card: when a factory-team block becomes one, what it reads, and its rows.
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, type IdentityPage, type ProjectIdentity } from "@/lib/factoryApi";
import { LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import type { TeamFence } from "@/lib/factoryFences";
import { teamEditorReturn } from "@/projectHome/projectHomeNavigation";
import { BlockRenderer } from "./BlockRenderer";
import { FactoryTeamCardView, type FactoryTeamCardProject } from "./FactoryTeamCard";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const ENGINEER_ID = "a".repeat(32);
const REVIEWER_ID = "b".repeat(32);

function identity(overrides: Partial<ProjectIdentity> & Pick<ProjectIdentity, "id" | "name">) {
  return {
    is_lead: false,
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    reviewer: false,
    retired: null,
    ...overrides,
  } as ProjectIdentity;
}

const TEAM: ProjectIdentity[] = [
  identity({ id: "orchestrator", name: "Otto", is_lead: true, active_session_id: "lead-1" }),
  identity({ id: ENGINEER_ID, name: "Frontend Engineer", active_session_id: "engineer-1" }),
  identity({ id: REVIEWER_ID, name: "QA Engineer" }),
];
const BLOCK: Omit<TeamFence, "kind"> = {
  title: "Your feature team is ready",
  roles: [
    { id: "orchestrator", summary: "Coordinates the project" },
    { id: ENGINEER_ID, summary: "Builds the interface" },
    { id: REVIEWER_ID, summary: "Tests the feature" },
  ],
};
const MANAGER: FactoryTeamCardProject = {
  projectId: PROJECT_ID,
  projectName: "Payments",
  canManage: true,
};

let client: QueryClient;
let requests: string[];

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location" data-state={JSON.stringify(location.state ?? null)}>
      {location.pathname + location.search}
    </output>
  );
}

/** Where a click moved the router: its search and the team editor's way back, if any. */
function opened() {
  const probe = screen.getByTestId("location");
  const href = new URL(probe.textContent!, "http://localhost");
  return {
    pathname: href.pathname,
    search: Object.fromEntries(href.searchParams),
    back: teamEditorReturn(JSON.parse(probe.dataset.state!)),
  };
}

beforeEach(() => {
  requests = [];
  vi.stubGlobal("fetch", async (input: string | Request) => {
    requests.push(typeof input === "string" ? input : input.url);
    return new Response("{}", { status: 503 });
  });
  // Seeded reads stay fresh, so a request in a test is one the card made on its own.
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
  client.setQueryData<IdentityPage>(factoryKeys.identities(PROJECT_ID), {
    data: TEAM,
    next_cursor: null,
    router_identity_id: null,
  } as IdentityPage);
  client.setQueryData(["session", "lead-1"], { id: "lead-1", harness: "claude-native" });
  client.setQueryData(["session", "engineer-1"], { id: "engineer-1", harness: "codex-native" });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function show(
  project: FactoryTeamCardProject | null | "loading" = MANAGER,
  block: Omit<TeamFence, "kind"> = BLOCK,
): void {
  const wrap = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        {children}
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>
  );
  render(
    <FactoryTeamCardView fence={block} project={project} fallback={<pre>the block as code</pre>} />,
    { wrapper: wrap },
  );
}

describe("the team card", () => {
  it("lists each role by its current name, with the block's summary", () => {
    show();
    const card = screen.getByRole("region", { name: "Your feature team is ready" });
    expect(card).toHaveTextContent("· 3 roles");
    const rows = within(card).getAllByTestId("factory-team-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringMatching(/Otto.*Coordinates the project/),
      expect.stringMatching(/Frontend Engineer.*Builds the interface/),
      expect.stringContaining("QA Engineer· No session yetTests the feature"),
    ]);
    expect(rows[2]).toHaveTextContent("No session yet");
    // A session's harness badges its role's avatar.
    const badged = rows.map((row) => within(row).queryByTestId("factory-team-harness") !== null);
    expect(badged).toEqual([true, true, false]);
    const lead = within(rows[0]).getByRole("link", { name: "Edit Otto" });
    expect(lead).toHaveAttribute("title", "Edit role · Claude Code");
    expect(lead).toHaveAccessibleDescription("Claude Code");
    // The stretched link owns the whole row's hover and click target.
    expect(lead).toHaveClass("after:absolute", "after:inset-0");
    const engineer = within(rows[1]).getByRole("link", { name: "Edit Frontend Engineer" });
    expect(engineer).toHaveAttribute("title", "Edit role · Codex");
    expect(engineer).toHaveAccessibleDescription("Codex");
    expect(requests).toEqual([]);
  });

  it("lists the Lead first when the block names a newer role before it", () => {
    show(MANAGER, { roles: [BLOCK.roles[2]!, BLOCK.roles[0]!, BLOCK.roles[1]!] });
    const rows = screen.getAllByTestId("factory-team-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringContaining("OttoCoordinates the project"),
      expect.stringContaining("QA Engineer· No session yetTests the feature"),
      expect.stringContaining("Frontend EngineerBuilds the interface"),
    ]);
    // Each harness badge stays on its own role's row.
    const badged = rows.map((row) => within(row).queryByTestId("factory-team-harness") !== null);
    expect(badged).toEqual([true, false, true]);
  });

  it("reads a badge's session without refreshing its runner state", async () => {
    vi.stubGlobal("fetch", async (input: string | Request) => {
      requests.push(typeof input === "string" ? input : input.url);
      return Response.json({
        id: "engineer-1",
        labels: {},
        created_at: 0,
        harness: "codex-native",
      });
    });
    client.removeQueries({ queryKey: ["session", "engineer-1"] });
    show();
    const engineer = screen.getAllByTestId("factory-team-row")[1]!;
    expect(await within(engineer).findByTestId("factory-team-harness")).toBeInTheDocument();
    expect(requests).toHaveLength(1);
    const url = new URL(requests[0]!, "http://localhost");
    expect(url.pathname).toBe("/v1/sessions/engineer-1");
    expect(url.searchParams.has("refresh_state")).toBe(false);
  });

  it("doesn't send a failed badge read again when the card remounts", async () => {
    client.removeQueries({ queryKey: ["session", "engineer-1"] });
    show();
    await waitFor(() =>
      expect(client.getQueryState(["session", "engineer-1"])?.status).toBe("error"),
    );
    cleanup();
    show();
    expect(screen.getByTestId("factory-team-card")).toBeVisible();
    expect(requests).toHaveLength(1);
  });

  it("opens a row's role in the team editor, with Back to the chat that showed the card", () => {
    show({ ...MANAGER, chatSessionId: "lead-1" });
    const rows = screen.getAllByTestId("factory-team-row");
    // Each row is one link to its role, a role with no session too, and no separate Edit.
    expect(rows.map((row) => within(row).getAllByRole("link").length)).toEqual([1, 1, 1]);
    expect(screen.queryByText("Edit")).toBeNull();
    const engineer = within(rows[1]!).getByRole("link", { name: "Edit Frontend Engineer" });
    expect(engineer).toHaveAttribute("title", "Edit role · Codex");
    expect(within(rows[2]!).getByRole("link", { name: "Edit QA Engineer" })).toBeVisible();
    fireEvent.click(engineer);
    expect(opened()).toEqual({
      pathname: "/projects/Payments",
      search: {
        projectId: PROJECT_ID,
        tab: "rules",
        rules_section: "team",
        team_member: ENGINEER_ID,
      },
      back: { sessionId: "lead-1", steps: 1 },
    });
  });

  it("opens the read-only team editor for a viewer who can't manage the team", () => {
    show({ ...MANAGER, canManage: false });
    expect(screen.queryByRole("link", { name: /^Edit / })).toBeNull();
    const engineer = screen.getByRole("link", { name: "View Frontend Engineer" });
    expect(engineer).toHaveAttribute("title", "View role · Codex");
    fireEvent.click(engineer);
    // Outside a role's chat, the editor has no chat to go back to.
    expect(opened()).toMatchObject({
      search: { tab: "rules", rules_section: "team", team_member: ENGINEER_ID },
      back: null,
    });
  });

  it("shows a retired role as retired, still opening it in the team editor", () => {
    client.setQueryData<IdentityPage>(factoryKeys.identities(PROJECT_ID), {
      data: TEAM.map((member) =>
        member.id === ENGINEER_ID ? { ...member, retired: { retired_at: 1, reason: "" } } : member,
      ),
      next_cursor: null,
      router_identity_id: null,
    } as IdentityPage);
    show();
    const [, engineer] = screen.getAllByTestId("factory-team-row");
    expect(engineer).toHaveTextContent(/Frontend Engineer.*· RetiredBuilds the interface/);
    fireEvent.click(within(engineer!).getByRole("link", { name: "Edit Frontend Engineer" }));
    expect(opened().search).toMatchObject({ team_member: ENGINEER_ID });
  });

  it("uses the default title when the block has none", () => {
    show(MANAGER, { roles: BLOCK.roles });
    expect(screen.getByRole("region", { name: "Your team is ready" })).toBeVisible();
  });

  it("waits for the project in its own frame", () => {
    show("loading");
    const card = screen.getByRole("region", { name: "Your feature team is ready" });
    expect(card).toHaveTextContent("· Loading…");
    expect(card).toHaveAttribute("aria-busy", "true");
    expect(requests).toEqual([]);
  });

  const stranger: Omit<TeamFence, "kind"> = { roles: [{ id: "c".repeat(32), summary: "x" }] };
  it.each<[string, FactoryTeamCardProject | null, Omit<TeamFence, "kind">]>([
    ["no project", null, BLOCK],
    ["a role that isn't on this team", MANAGER, stranger],
  ])("falls back to the code block for %s", (_name, project, block) => {
    show(project, block);
    expect(screen.queryByTestId("factory-team-card")).toBeNull();
    expect(screen.getByText("the block as code")).toBeVisible();
  });

  it("falls back to the code block when the team can't be read", async () => {
    client.removeQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
    show();
    expect(await screen.findByText("the block as code")).toBeVisible();
    expect(requests).toEqual([expect.stringContaining(`/projects/${PROJECT_ID}/identities`)]);
  });

  it("shows its loading frame while the team's read is out, and code while it's paused", async () => {
    vi.stubGlobal("fetch", () => new Promise<Response>(() => {}));
    client.removeQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
    onlineManager.setOnline(false);
    try {
      show();
      expect(screen.getByText("the block as code")).toBeVisible();
    } finally {
      onlineManager.setOnline(true);
    }
    expect(await screen.findByText("· Loading…")).toBeVisible();
    expect(screen.queryByText("the block as code")).toBeNull();
  });

  it("stays a card when a later read of the team fails", async () => {
    show();
    await client.refetchQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.identities(PROJECT_ID))?.status).toBe("error"),
    );
    expect(screen.getByTestId("factory-team-card")).toBeVisible();
    expect(screen.queryByText("the block as code")).toBeNull();
  });
});

// A Lead's reply ends setup with the block, against a fake server.
describe("a factory-team block in a Lead's reply", () => {
  const LEAD_SESSION = "lead-session-42";
  const PROJECT = `/v1/projects/${PROJECT_ID}`;
  const reply = (body: unknown) => ({
    kind: "text" as const,
    itemId: "t1",
    text: `Here's your team:\n\n\`\`\`factory-team\n${JSON.stringify(body)}\n\`\`\``,
    final: true,
  });

  function serve({ beta = true, level = LEVEL_MANAGE, teamFails = false } = {}) {
    const paths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        paths.push(url.pathname);
        if (url.pathname === `${PROJECT}/factory`) {
          return Response.json({
            project_id: PROJECT_ID,
            enabled: true,
            beta_available: beta,
            stages: { stages: [] },
            permission_level: level,
          });
        }
        if (url.pathname === "/v1/factory/shared-projects")
          return Response.json({ data: [{ id: PROJECT_ID, name: "Payments" }], next_cursor: null });
        if (url.pathname === `${PROJECT}/identities`) {
          if (teamFails) return Response.json({ detail: "Unavailable" }, { status: 500 });
          return Response.json({ data: TEAM, next_cursor: null, router_identity_id: null });
        }
        return Response.json({}, { status: 503 });
      }),
    );
    return paths;
  }

  function renderReply(body: unknown, { factory = true, roleSession = true } = {}) {
    const transcript = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    transcript.setQueryData(["session", LEAD_SESSION], {
      projectId: PROJECT_ID,
      labels: roleSession ? { "omnigent.project_identity_id": "orchestrator" } : {},
    });
    transcript.setQueryData(["projects"], []);
    return render(
      <QueryClientProvider client={transcript}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
          <MemoryRouter>
            <ConversationScopeContext.Provider value={LEAD_SESSION}>
              <BlockRenderer items={[reply(body)]} sessionStatus="idle" />
            </ConversationScopeContext.Provider>
            <LocationProbe />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  const codeBlocks = (container: HTMLElement) => container.querySelectorAll(".chat-code-block");

  it("renders as the team card, named from the project's team", async () => {
    serve({ level: LEVEL_READ });
    renderReply({ title: BLOCK.title, roles: BLOCK.roles });
    const card = await screen.findByRole("region", { name: "Your feature team is ready" });
    expect(await within(card).findAllByTestId("factory-team-row")).toHaveLength(3);
    // A viewer reading a shared project below Manager views the roles instead.
    expect(within(card).queryByRole("link", { name: /^Edit / })).toBeNull();
    expect(within(card).getAllByRole("link", { name: /^View / })).toHaveLength(3);
  });

  it("stays code while the project's read is paused offline, then shows the card", async () => {
    serve();
    onlineManager.setOnline(false);
    try {
      const { container } = renderReply({ title: BLOCK.title, roles: BLOCK.roles });
      expect(codeBlocks(container)).toHaveLength(1);
      expect(screen.queryByTestId("factory-team-card")).toBeNull();
    } finally {
      onlineManager.setOnline(true);
    }
    expect(await screen.findByRole("region", { name: BLOCK.title })).toBeVisible();
  });

  it("lets a Manager edit a role, with Back to the Lead's chat", async () => {
    serve({ level: LEVEL_MANAGE });
    renderReply({ roles: [BLOCK.roles[1]] });
    fireEvent.click(await screen.findByRole("link", { name: "Edit Frontend Engineer" }));
    expect(opened()).toMatchObject({
      search: { tab: "rules", rules_section: "team", team_member: ENGINEER_ID },
      back: { sessionId: LEAD_SESSION, steps: 1 },
    });
  });

  it("stays code for a role the project doesn't have", async () => {
    const paths = serve();
    const view = renderReply({ roles: [{ id: "c".repeat(32), summary: "Not on this team" }] });
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(paths).toContain(`${PROJECT}/identities`);
  });

  it("stays code when the team can't be read", async () => {
    const paths = serve({ teamFails: true });
    const view = renderReply({ roles: BLOCK.roles });
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByTestId("factory-team-card")).toBeNull();
    expect(paths).toContain(`${PROJECT}/identities`);
  });

  it("stays code on a project without beta features", async () => {
    serve({ beta: false });
    const view = renderReply({ roles: BLOCK.roles });
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByTestId("factory-team-card")).toBeNull();
  });

  it.each([
    ["with Factory off", { factory: false }],
    ["outside a Factory role's session", { roleSession: false }],
  ])("stays code %s, and reads nothing", async (_case, options) => {
    const paths = serve();
    const view = renderReply({ roles: BLOCK.roles }, options);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(paths).toEqual([]);
  });
});
