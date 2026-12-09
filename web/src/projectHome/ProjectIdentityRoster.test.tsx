import { ProjectPanelLayout } from "./ProjectPanelLayout";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type * as Conversations from "@/hooks/useConversations";
import type * as ProjectsApi from "@/lib/projectsApi";
import type { ProjectIdentity, SetupProposal } from "@/lib/projectsApi";
import type * as TicketsApi from "@/lib/projectTicketsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import { sendUserMessage } from "@/lib/sessionsApi";
import { resetProjectSetupSends } from "./askLead";
import { ProjectIdentityRoster, VISIBLE_ROSTER_LIMIT } from "./ProjectIdentityRoster";

const names = ["Reviewer", "Comms", "Merger", "Designer", "QA Lead", "Docs Writer"];
const identities: ProjectIdentity[] = names.map((name, index) => ({
  id: `id-${index}`,
  project_id: "p1",
  name,
  builtin: false,
  instructions: "",
  agent_id: null,
  model: null,
  effort: null,
  active_session_id: null,
  // The last persona is working, so it is kept in view.
  active_session_state: index === names.length - 1 ? "busy" : "idle",
}));

const project = vi.hoisted(() => ({
  record: { id: "p1", name: "P", main_session_id: "lead-session" } as Record<string, unknown>,
  setup: null as SetupProposal | null,
}));
const copied = vi.hoisted(() => ({
  name: "Backend Engineer",
  summary: "You own the export API.",
  instructions: "You own the export API.",
  scope: null,
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof Conversations>()),
  useProjects: () => ({ data: [{ id: "src", name: "Billing" }] }),
}));
vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof TicketsApi>()),
  getTicketStages: vi.fn(async () => ({ stages: [], occupied_stage_ids: [] })),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_setup_proposals: true }),
}));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApi>()),
  openProjectIdentitySession: vi.fn(async () => ({ session_id: "s-reviewer" })),
  getProject: vi.fn(async () => project.record),
  listIdentityProposals: vi.fn(async () => []),
  getSetupProposal: vi.fn(async () => project.setup),
  getTeamPack: vi.fn(async () => ({
    source: { project_id: "src", name: "Billing" },
    roles: [copied],
    stages: null,
    mandate: null,
    description: null,
  })),
  listProjectShares: vi.fn(async () => ({ owner_user_id: "owner", data: [] })),
  importSetupProposal: vi.fn(async () => {
    project.setup = {
      id: "setup-1",
      reason: "Copied from Billing",
      roles: [copied],
      description: null,
      mandate: null,
      stages: null,
      stale: [],
      created_at: 0,
      // The owner made it, so no session proposed it.
      proposed_by: { user_id: "owner", session_id: null },
    };
    return { ...project.setup, skipped_roles: [] };
  }),
  applySetupProposal: vi.fn(async () => {
    // Applying consumes the proposal and hires the role, as the real route does.
    project.setup = null;
    roster.only = [...(roster.only ?? []), { ...identities[0], id: "be", name: copied.name }];
    return {
      id: "setup-1",
      applied: 1,
      failed: 0,
      results: [{ item: "role", name: copied.name, status: "applied" }],
      notified: false,
    };
  }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  sendUserMessage: vi.fn(async () => ({ queued: false })),
  getSessionSlim: vi.fn(async () => ({ id: "lead-session", harness: "claude-native" })),
}));

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

const roster = vi.hoisted(() => ({ only: null as ProjectIdentity[] | null }));
vi.mock("./useProjectIdentities", () => ({
  projectIdentitiesKey: (projectId: string | null) => ["project-identities", projectId],
  useProjectIdentities: () => ({ data: roster.only ?? identities }),
}));

describe("ProjectIdentityRoster", () => {
  it("shows at most the limit in the header and the rest in a +N menu", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <TooltipProvider>
            <ProjectIdentityRoster projectId="p1" projectName="P" />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const shown = screen.getAllByTestId("project-identity-button");
    expect(shown).toHaveLength(VISIBLE_ROSTER_LIMIT);
    expect(shown[0]).toHaveAccessibleName("Talk to Docs Writer (working)");
    const more = screen.getByRole("button", { name: "2 more team members" });
    expect(more).toHaveTextContent("+2");
    fireEvent.pointerDown(more, { button: 0, ctrlKey: false });
    const menu = screen.getByRole("menu");
    const items = within(menu).getAllByRole("menuitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Designer");
    expect(items[1]).toHaveTextContent("QA Lead");
  });
});

describe("ProjectIdentityRoster on phones", () => {
  it("folds the Lead, every persona and Edit team into one Team menu", async () => {
    const viewport = await import("@/hooks/useIsMobileViewport");
    const mobile = vi.spyOn(viewport, "useIsMobileViewport").mockReturnValue(true);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <TooltipProvider>
            <ProjectIdentityRoster
              projectId="p1"
              projectName="P"
              leadPath="/projects/P/orchestrator"
            />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.queryAllByTestId("project-identity-button")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: "Edit team" })).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Team" }), {
      button: 0,
      ctrlKey: false,
    });
    const items = within(screen.getByRole("menu")).getAllByRole("menuitem");
    // The Lead, every persona, then Edit team.
    expect(items).toHaveLength(names.length + 2);
    expect(items[0]).toHaveTextContent("Lead");
    expect(items.at(-1)).toHaveTextContent("Edit team");
    mobile.mockRestore();
  });
});

describe("ProjectIdentityRoster side chat", () => {
  // From the Agent team panel the chat replaces the panel, so the page keeps its width.
  it.each([
    [false, "/projects/p1?tickets=a&panel=team&persona=s-reviewer"],
    [true, "/projects/p1?tickets=a&persona=s-reviewer"],
  ])("opens a persona beside the board with inline=%s", async (inline, opened) => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/projects/P?tickets=a&panel=team"]}>
          <TooltipProvider>
            {inline ? (
              <ProjectPanelLayout title="Agent team" onClose={() => {}}>
                <ProjectIdentityRoster projectId="p1" projectName="P" inline />
              </ProjectPanelLayout>
            ) : (
              <ProjectIdentityRoster projectId="p1" projectName="P" />
            )}
          </TooltipProvider>
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    if (inline) {
      expect(screen.getAllByRole("button", { name: /^Talk to/ })).toHaveLength(names.length);
      const heading = screen.getByRole("heading", { name: `Agent team (${names.length})` });
      expect(
        within(heading.parentElement!).getByRole("button", { name: "Edit team" }),
      ).toBeVisible();
      expect(screen.queryByText("Talk to an agent or manage this project's team.")).toBeNull();
      expect(screen.queryByRole("button", { name: "2 more team members" })).toBeNull();
    }
    fireEvent.click(screen.getByRole("button", { name: "Talk to Reviewer" }));
    expect(await screen.findByText(opened)).toBeInTheDocument();
  });
});

describe("ProjectIdentityRoster with only the Lead", () => {
  const lead: ProjectIdentity = {
    ...identities[0],
    id: "orchestrator",
    name: "Lead",
    builtin: true,
    active_session_id: "lead-session",
  };
  afterEach(() => {
    roster.only = null;
    project.record = { id: "p1", name: "P", main_session_id: "lead-session" };
    project.setup = null;
    resetProjectSetupSends();
  });

  function renderPanel(entry = "/projects/p1?tickets=a&panel=team") {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[entry]}>
          <TooltipProvider>
            <ProjectPanelLayout title="Agent team" onClose={() => {}}>
              <ProjectIdentityRoster
                projectId="p1"
                projectName="P"
                leadPath="/projects/p1/orchestrator?tickets=a"
                inline
              />
            </ProjectPanelLayout>
          </TooltipProvider>
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("asks the Lead to set up the team, then opens the Lead's chat", async () => {
    roster.only = [lead];
    renderPanel();
    const card = await screen.findByTestId("team-setup-card");
    expect(card).toHaveTextContent("No teammates yet");
    fireEvent.click(within(card).getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(sendUserMessage).toHaveBeenCalledExactlyOnceWith("lead-session", "/project-setup"),
    );
    expect(await screen.findByText("/projects/p1/orchestrator?tickets=a")).toBeInTheDocument();
    // The Lead accepted it, so the card leaves before any proposal arrives.
    expect(screen.queryByTestId("team-setup-card")).toBeNull();
  });

  it("opens the import picker when a new project asked to copy a team", async () => {
    roster.only = [lead];
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/projects/p1?panel=team&importTeam=1"]}>
          <TooltipProvider>
            <ProjectPanelLayout title="Agent team" onClose={() => {}}>
              <ProjectIdentityRoster
                projectId="p1"
                projectName="P"
                leadPath="/projects/p1/orchestrator"
                inline
              />
            </ProjectPanelLayout>
          </TooltipProvider>
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("import-team-dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    // Closing it drops the request from the URL, so a reload doesn't reopen it.
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe("/projects/p1?panel=team"),
    );
  });

  it("keeps a copy's review open while it replaces the setup card and hires its roles", async () => {
    roster.only = [lead];
    renderPanel("/projects/p1?panel=team&importTeam=1");
    fireEvent.change(await screen.findByRole("combobox", { name: "Project" }), {
      target: { value: "src" },
    });
    fireEvent.click(await screen.findByRole("radio", { name: /Copy as is/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review the copy" }));
    // The pending copy swaps the setup card for the banner; its review stays open.
    await screen.findByTestId("setup-proposal-banner");
    expect(screen.queryByTestId("team-setup-card")).toBeNull();
    const review = screen.getByTestId("setup-proposal-dialog");
    expect(review).toHaveTextContent("Copied from Billing");
    fireEvent.click(within(review).getByRole("button", { name: "Apply" }));
    // Hiring the role leaves the card's branch too; the results stay, and no one was told.
    const results = await screen.findByTestId("setup-apply-results");
    expect(results).toHaveTextContent("Backend EngineerDone");
    // The open dialog hides the panel behind it from role queries.
    expect(
      await screen.findByRole("button", { name: "Talk to Backend Engineer", hidden: true }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("setup-proposal-dialog")).toHaveTextContent(
      "New roles appear in the Team panel.",
    );
    expect(screen.getByTestId("setup-proposal-dialog")).not.toHaveTextContent("has been told");
  });

  it("leaves the setup to the owner", async () => {
    roster.only = [lead];
    project.record = { ...project.record, shared: true };
    renderPanel();
    expect(await screen.findByRole("link", { name: "Lead" })).toBeVisible();
    await waitFor(() => expect(screen.queryByTestId("team-setup-card")).toBeNull());
  });

  it("shows the Lead's live setup in place of the setup card, without a badge", async () => {
    roster.only = [lead];
    project.setup = {
      id: "setup-1",
      reason: "Setting up with you.",
      roles: [],
      description: null,
      mandate: null,
      stages: null,
      stale: [],
      created_at: 0,
      proposed_by: { user_id: null, session_id: "lead-session" },
    };
    renderPanel();
    expect(await screen.findByTestId("live-setup")).toHaveTextContent(
      "The Lead is asking about your project in its chat",
    );
    expect(screen.queryByTestId("team-setup-card")).toBeNull();
    // Nothing waits for the owner yet, so Edit team shows no count.
    expect(screen.queryByTestId("project-team-proposals-badge")).toBeNull();
  });

  it("drops a member's copy request from the URL without opening the picker", async () => {
    roster.only = [lead];
    project.record = { ...project.record, shared: true };
    renderPanel("/projects/p1?panel=team&importTeam=1");
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe("/projects/p1?panel=team"),
    );
    expect(screen.queryByTestId("import-team-dialog")).toBeNull();
  });

  it("drops the prompt once the team has roles", () => {
    renderPanel();
    expect(screen.queryByTestId("team-setup-card")).toBeNull();
  });
});
