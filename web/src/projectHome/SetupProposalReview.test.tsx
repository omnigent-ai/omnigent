import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as ProjectsApi from "@/lib/projectsApi";
import { applySetupProposal, dismissSetupProposal, type SetupProposal } from "@/lib/projectsApi";
import { SetupProposalBanner, setupSummary } from "./SetupProposalReview";

const state = vi.hoisted(() => ({
  shared: false,
  proposal: null as SetupProposal | null,
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_setup_proposals: true }),
}));
vi.mock("./useProjectAgentSession", () => ({
  projectRecordKey: (projectId: string | null) => ["project", projectId],
  useProjectRecord: () => ({ data: { id: "p1", shared: state.shared } }),
}));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApi>()),
  getSetupProposal: vi.fn(async () => state.proposal),
  applySetupProposal: vi.fn(async () => {
    // Applying consumes the proposal on the server, as the real route does.
    state.proposal = null;
    return {
      id: "setup-1",
      applied: 3,
      failed: 1,
      notified: true,
      results: [
        { item: "mandate", status: "applied" },
        { item: "stages", status: "skipped" },
        { item: "role", name: "Backend Engineer", status: "applied" },
        {
          item: "role",
          name: "Reviewer",
          status: "failed",
          detail: "An identity named Reviewer already exists",
        },
      ],
    };
  }),
  dismissSetupProposal: vi.fn(async () => ({ id: "setup-1", dismissed: true })),
}));

function proposal(overrides: Partial<SetupProposal> = {}): SetupProposal {
  return {
    id: "setup-1",
    reason: "From your setup interview.",
    roles: [
      {
        name: "Backend Engineer",
        summary: "Owns the export API",
        instructions: "You are the Backend Engineer.",
        scope: null,
      },
      {
        name: "Reviewer",
        summary: "Reviews every change",
        instructions: "You review.",
        scope: null,
      },
    ],
    description: null,
    mandate: "## Goal\nShip it.",
    stages: {
      stages: [
        { id: "open", name: "Open" },
        { id: "done", name: "Done", is_complete: true },
      ],
    },
    stale: [],
    created_at: 0,
    proposed_by: { user_id: null, session_id: "lead" },
    ...overrides,
  };
}

function renderBanner() {
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <SetupProposalBanner projectId="p1" />
    </QueryClientProvider>,
  );
  return client;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  state.shared = false;
  state.proposal = null;
});

describe("the Lead's proposed setup", () => {
  it("sums up what a proposal covers", () => {
    expect(setupSummary(proposal())).toBe("2 roles · mandate · stages");
    expect(setupSummary(proposal({ roles: [], mandate: null, description: "" }))).toBe(
      "description · stages",
    );
  });

  it("shows the owner a banner that opens the review, and applies only what is ticked", async () => {
    state.proposal = proposal();
    renderBanner();
    const banner = await screen.findByTestId("setup-proposal-banner");
    expect(banner).toHaveTextContent("The Lead proposed a setup · 2 roles · mandate · stages");
    fireEvent.click(within(banner).getByRole("button", { name: "Review" }));
    const dialog = screen.getByTestId("setup-proposal-dialog");
    expect(dialog).toHaveTextContent("From your setup interview.");
    // Untick the Reviewer and the stages; edit the engineer's persona.
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /Reviewer/ }));
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Stages" }));
    fireEvent.click(within(dialog).getAllByRole("button", { name: "Edit persona" })[0]);
    fireEvent.change(within(dialog).getByLabelText("Backend Engineer persona"), {
      target: { value: "You own the API." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Apply" }));
    await waitFor(() =>
      expect(applySetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1", {
        description: false,
        mandate: true,
        stages: false,
        roles: ["Backend Engineer"],
        instructions: { "Backend Engineer": "You own the API." },
      }),
    );
    // Every part's outcome is shown, failures with their reason.
    const results = await within(dialog).findByTestId("setup-apply-results");
    expect(results).toHaveTextContent("Backend EngineerDone");
    expect(results).toHaveTextContent("ReviewerFailed: An identity named Reviewer already exists");
    // The Lead proposed it, so it hears the outcome.
    expect(dialog).toHaveTextContent("The Lead has been told what was applied.");
    expect(within(dialog).queryByRole("button", { name: "Apply" })).toBeNull();
  });

  it("doesn't claim the Lead heard when no session could be told", async () => {
    state.proposal = proposal();
    renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => {
      state.proposal = null;
      return {
        id: "setup-1",
        applied: 1,
        failed: 0,
        results: [{ item: "mandate", status: "applied" }],
        notified: false,
      };
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const dialog = screen.getByTestId("setup-proposal-dialog");
    await within(dialog).findByTestId("setup-apply-results");
    expect(dialog).toHaveTextContent("New roles appear in the Team panel.");
    expect(dialog).not.toHaveTextContent("has been told");
  });

  it("can't apply a proposal the Lead replaced while it was open", async () => {
    state.proposal = proposal();
    const client = renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    state.proposal = proposal({ id: "setup-2", reason: "A newer plan." });
    // What the projects_changed event does when the Lead proposes again.
    await client.invalidateQueries({ queryKey: ["project"] });
    const dialog = screen.getByTestId("setup-proposal-dialog");
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "The Lead replaced this with a newer proposal",
    );
    expect(within(dialog).getByRole("button", { name: "Apply" })).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Review the new one" }));
    expect(await screen.findByText("A newer plan.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
  });

  it("shows a part that went stale during the review and stops sending it", async () => {
    state.proposal = proposal();
    renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => {
      state.proposal = proposal({ stale: ["mandate"] });
      throw new Error("The project's mandate changed since the Lead proposed this");
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const mandate = await screen.findByRole("checkbox", { name: "Mandate" });
    await waitFor(() => expect(mandate).toBeDisabled());
    expect(mandate).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() =>
      expect(vi.mocked(applySetupProposal).mock.calls.at(-1)?.[2]).toMatchObject({
        mandate: false,
        stages: true,
      }),
    );
  });

  it("can't apply a part that changed since it was proposed", async () => {
    state.proposal = proposal({ stale: ["mandate"] });
    renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    const dialog = screen.getByTestId("setup-proposal-dialog");
    const mandate = within(dialog).getByRole("checkbox", { name: "Mandate" });
    expect(mandate).toBeDisabled();
    expect(mandate).not.toBeChecked();
    expect(dialog).toHaveTextContent("It changed since the Lead proposed this");
  });

  it("dismisses the proposal without applying anything", async () => {
    state.proposal = proposal();
    renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() =>
      expect(dismissSetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1"),
    );
    expect(applySetupProposal).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByTestId("setup-proposal-dialog")).toBeNull());
  });

  it("shows nothing to a member, or when nothing is pending", async () => {
    state.proposal = proposal();
    state.shared = true;
    renderBanner();
    await waitFor(() => expect(screen.queryByTestId("setup-proposal-banner")).toBeNull());
    cleanup();
    state.shared = false;
    state.proposal = null;
    renderBanner();
    await waitFor(() => expect(screen.queryByTestId("setup-proposal-banner")).toBeNull());
  });
});
