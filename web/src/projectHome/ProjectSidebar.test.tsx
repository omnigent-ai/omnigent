import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { SetupProposal } from "@/lib/projectsApi";
import type * as MobileViewport from "@/hooks/useIsMobileViewport";
import type * as SetupReview from "./SetupProposalReview";
import { ProjectSidebar } from "./ProjectSidebar";

const state = vi.hoisted(() => ({
  setup: null as SetupProposal | null,
  phone: false,
}));
vi.mock("./useProjectTickets", () => ({ useTicketProject: () => ({ projectId: "p1" }) }));
vi.mock("./useProjectAgentSession", () => ({ useProjectRecord: () => ({ data: { id: "p1" } }) }));
vi.mock("./ProjectIdentityRoster", () => ({
  ProjectIdentityRoster: () => <div data-testid="team-roster" />,
}));
vi.mock("./ProjectFilesView", () => ({ ProjectFilesView: () => <div data-testid="files" /> }));
vi.mock("./ProjectAutomations", () => ({ ProjectAutomations: () => null }));
vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof MobileViewport>()),
  useIsMobileViewport: () => state.phone,
}));
vi.mock("./SetupProposalReview", async (importOriginal) => ({
  ...(await importOriginal<typeof SetupReview>()),
  useOwnersPendingSetup: () => state.setup,
}));

/** The Lead's live setup with *roles* waiting, as proposal *id*. */
function liveSetup(id: string, roles: string[] = []): SetupProposal {
  return {
    id,
    reason: "Setting up with you.",
    roles: roles.map((name) => ({ name, summary: "Owns it.", instructions: "You.", scope: null })),
    description: null,
    mandate: null,
    stages: null,
    stale: [],
    created_at: 0,
    proposed_by: { user_id: null, session_id: "lead" },
  };
}

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function renderSidebar(entry = "/projects/P/orchestrator") {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[entry]}>
        <TooltipProvider>
          <ProjectSidebar projectName="P" />
        </TooltipProvider>
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  state.setup = null;
  state.phone = false;
});

describe("the live setup in the project sidebar", () => {
  it("opens the Team panel for each new proposal, and stays closed once closed", () => {
    state.setup = liveSetup("setup-1");
    const view = renderSidebar();
    expect(screen.getByTestId("team-roster")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("panel=team");
    // Closing it is respected, even after a reload, while the proposal stays the same.
    fireEvent.click(screen.getByRole("tab", { name: "Agent team" }));
    expect(screen.queryByTestId("team-roster")).toBeNull();
    view.unmount();
    renderSidebar();
    expect(screen.queryByTestId("team-roster")).toBeNull();
    // The Lead's next round brings new parts: the panel opens again.
    cleanup();
    state.setup = liveSetup("setup-2", ["Backend Engineer"]);
    renderSidebar();
    expect(screen.getByTestId("team-roster")).toBeInTheDocument();
  });

  it("leaves another open tool alone and marks the Team icon instead", () => {
    state.setup = liveSetup("setup-1", ["Backend Engineer", "Reviewer"]);
    renderSidebar("/projects/P/orchestrator?panel=files");
    expect(screen.getByTestId("files")).toBeInTheDocument();
    expect(screen.queryByTestId("team-roster")).toBeNull();
    expect(screen.getByRole("tab", { name: "Agent team, 2 waiting for you" })).toBeInTheDocument();
    expect(screen.getByTestId("team-setup-dot")).toBeInTheDocument();
  });

  it("never opens itself on a phone, where it would cover the screen", () => {
    state.phone = true;
    state.setup = liveSetup("setup-1", ["Backend Engineer"]);
    renderSidebar();
    expect(screen.queryByTestId("team-roster")).toBeNull();
    expect(screen.getByTestId("location")).not.toHaveTextContent("panel=team");
  });

  it("shows no dot while nothing waits", () => {
    state.setup = liveSetup("setup-1");
    renderSidebar("/projects/P/orchestrator?panel=files");
    expect(screen.queryByTestId("team-setup-dot")).toBeNull();
    expect(screen.getByRole("tab", { name: "Agent team" })).toBeInTheDocument();
  });
});
