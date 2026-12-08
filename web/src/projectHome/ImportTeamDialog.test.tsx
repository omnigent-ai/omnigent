import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as ProjectsApi from "@/lib/projectsApi";
import { importSetupProposal } from "@/lib/projectsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import { sendUserMessage } from "@/lib/sessionsApi";
import { ImportTeamDialog, leadImportRequest } from "./ImportTeamDialog";

const state = vi.hoisted(() => ({ occupied: [] as string[] }));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({
    data: [
      { id: "here", name: "Invoices" },
      { id: "src", name: "Billing" },
      { id: null, name: "Old label" },
    ],
  }),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_setup_proposals: true }),
}));
vi.mock("./useProjectAgentSession", () => ({
  projectRecordKey: (projectId: string | null) => ["project", projectId],
  useProjectRecord: () => ({ data: { id: "here", main_session_id: "lead", shared: false } }),
}));
vi.mock("./useProjectIdentities", () => ({
  projectIdentitiesKey: (projectId: string | null) => ["project-identities", projectId],
  useProjectIdentities: () => ({
    data: [
      { id: "orchestrator", name: "Lead", builtin: true },
      { id: "r", name: "Reviewer", builtin: false },
    ],
  }),
}));
vi.mock("@/lib/projectTicketsApi", () => ({
  getTicketStages: vi.fn(async () => ({ stages: [], occupied_stage_ids: state.occupied })),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  sendUserMessage: vi.fn(async () => ({ queued: false })),
}));
const pack = {
  source: { project_id: "src", name: "Billing" },
  roles: [
    {
      name: "Backend Engineer",
      summary: "You own the export API.",
      instructions: "You own the export API.",
      scope: null,
    },
    { name: "Reviewer", summary: "You review.", instructions: "You review.", scope: null },
  ],
  stages: {
    stages: [
      { id: "open", name: "Open" },
      { id: "design", name: "Design" },
    ],
  },
  mandate: "## Goal\nBilling rules.",
  description: "Billing charter.",
};
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApi>()),
  getTeamPack: vi.fn(async () => pack),
  importSetupProposal: vi.fn(async () => ({
    id: "setup-1",
    reason: "Copied from Billing",
    roles: [pack.roles[0]],
    description: null,
    mandate: null,
    stages: pack.stages,
    stale: [],
    created_at: 0,
    proposed_by: { user_id: null, session_id: null },
    skipped_roles: ["Reviewer"],
  })),
}));

function renderDialog(onClose = vi.fn()) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ImportTeamDialog projectId="here" onClose={onClose} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return onClose;
}

async function chooseBilling() {
  const picker = screen.getByRole("combobox", { name: "Project" });
  expect(
    within(picker)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["Choose a project…", "Billing"]);
  fireEvent.change(picker, { target: { value: "src" } });
  await screen.findByText("Backend Engineer");
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  state.occupied = [];
});

describe("importing a team from another project", () => {
  it("asks the Lead to adapt the chosen roles and stages by default", async () => {
    const onClose = renderDialog();
    await chooseBilling();
    // The team's own Reviewer stays; the mandate and description are off by default.
    expect(screen.getByRole("checkbox", { name: /Reviewer/ })).toBeDisabled();
    expect(screen.getByText("Already on the team")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /Stages/ })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /Mandate/ })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: /Description/ })).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Ask the Lead" }));
    await waitFor(() =>
      expect(sendUserMessage).toHaveBeenCalledExactlyOnceWith(
        "lead",
        leadImportRequest("Billing", {
          roles: ["Backend Engineer"],
          stages: true,
          mandate: false,
          description: false,
        }),
      ),
    );
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(importSetupProposal).not.toHaveBeenCalled();
  });

  it("copies as is into a proposal and opens its review", async () => {
    renderDialog();
    await chooseBilling();
    fireEvent.click(screen.getByRole("radio", { name: /Copy as is/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review the copy" }));
    await waitFor(() =>
      expect(importSetupProposal).toHaveBeenCalledExactlyOnceWith("here", {
        source_project_id: "src",
        roles: ["Backend Engineer"],
        stages: true,
        mandate: false,
        description: false,
      }),
    );
    const review = await screen.findByTestId("setup-proposal-dialog");
    expect(review).toHaveTextContent("Copied from Billing");
    expect(sendUserMessage).not.toHaveBeenCalled();
  });

  it("won't copy stages onto a board that has tickets", async () => {
    state.occupied = ["open"];
    renderDialog();
    await chooseBilling();
    const stages = screen.getByRole("checkbox", { name: /Stages/ });
    await waitFor(() => expect(stages).toBeDisabled());
    expect(stages).not.toBeChecked();
    expect(screen.getByText("Only onto a board with no tickets")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: /Copy as is/ }));
    fireEvent.click(screen.getByRole("button", { name: "Review the copy" }));
    await waitFor(() =>
      expect(vi.mocked(importSetupProposal).mock.calls[0]?.[1]).toMatchObject({ stages: false }),
    );
  });

  it("words the Lead's request from what was chosen", () => {
    expect(
      leadImportRequest("Billing", {
        roles: ["PM", "QA"],
        stages: false,
        mandate: true,
        description: false,
      }),
    ).toBe(
      'Import the team from the project "Billing". Read it with sys_project_team_read, adapt ' +
        "anything specific to that project to this one, and propose it with " +
        "sys_project_setup_propose for me to review. Copy these roles: PM, QA; its mandate.",
    );
  });
});
