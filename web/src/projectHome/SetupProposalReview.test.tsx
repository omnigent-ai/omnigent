import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as ProjectsApi from "@/lib/projectsApi";
import {
  applySetupProposal,
  dismissSetupProposal,
  rejectSetupProposal,
  type SetupProposal,
} from "@/lib/projectsApi";
import {
  firstPlainLine,
  mandateChangePreview,
  SetupProposalBanner,
  setupSummary,
  stagesPreview,
} from "./SetupProposalReview";

const state = vi.hoisted(() => ({
  shared: false,
  proposal: null as SetupProposal | null,
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_setup_proposals: true }),
}));
vi.mock("./useProjectAgentSession", () => ({
  projectRecordKey: (projectId: string | null) => ["project", projectId],
  useProjectRecord: () => ({
    data: { id: "p1", shared: state.shared, mandate: "## Goal\nShip it someday." },
  }),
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
  rejectSetupProposal: vi.fn(async () => ({ id: "setup-1", rejected: [], notified: true })),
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
    // An owner's copied setup; the Lead's live setup has a session (see liveProposal).
    proposed_by: { user_id: "owner", session_id: null },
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
    expect(banner).toHaveTextContent("A setup is waiting for you · 2 roles · mandate · stages");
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

  it("lets the owner accept or reject each part of the Lead's live setup", async () => {
    state.proposal = liveProposal();
    // Accepting one part leaves the rest of the live setup pending.
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => ({
      id: "setup-1",
      applied: 1,
      failed: 0,
      results: [{ item: "role", name: "Backend Engineer", status: "applied" }],
      notified: true,
    }));
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    expect(live).toHaveTextContent("Setting up with the Lead · 3 waiting for you");
    // The mandate previews as what it adds, and as a diff against the current one.
    expect(live).toHaveTextContent("+4 −1 lines · Ship it.");
    fireEvent.click(within(live).getByRole("button", { name: "Show changes" }));
    expect(within(live).getByTestId("live-setup-mandate-diff")).toHaveTextContent(
      "You approve merges.",
    );
    fireEvent.click(within(live).getByRole("button", { name: "Accept Backend Engineer" }));
    await waitFor(() =>
      expect(applySetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1", {
        roles: ["Backend Engineer"],
        description: false,
        mandate: false,
        stages: false,
      }),
    );
    fireEvent.click(within(live).getByRole("button", { name: "Reject Mandate" }));
    await waitFor(() =>
      expect(rejectSetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1", {
        mandate: true,
      }),
    );
    fireEvent.click(within(live).getByRole("button", { name: "Reject Reviewer" }));
    await waitFor(() =>
      expect(vi.mocked(rejectSetupProposal).mock.calls.at(-1)?.[2]).toEqual({
        roles: ["Reviewer"],
      }),
    );
  });

  it("accepts everything that can still apply, and shows what failed", async () => {
    state.proposal = liveProposal({ stale: ["mandate"] });
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => ({
      id: "setup-1",
      applied: 1,
      failed: 1,
      results: [
        { item: "role", name: "Backend Engineer", status: "applied" },
        {
          item: "role",
          name: "Reviewer",
          status: "failed",
          detail: "An identity named Reviewer already exists",
        },
      ],
      notified: true,
    }));
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    expect(within(live).getByRole("button", { name: "Accept Mandate" })).toBeDisabled();
    fireEvent.click(within(live).getByRole("button", { name: "Accept all" }));
    await waitFor(() =>
      expect(applySetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1", {
        description: false,
        mandate: false,
        stages: false,
      }),
    );
    expect(await within(live).findByRole("alert")).toHaveTextContent(
      "Reviewer: Failed (An identity named Reviewer already exists)",
    );
  });

  it("says the Lead is still asking while nothing waits, and can end the setup", async () => {
    state.proposal = liveProposal({ roles: [], mandate: null });
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    expect(live).toHaveTextContent("The Lead is asking about your project in its chat");
    expect(within(live).queryByRole("button", { name: "Accept all" })).toBeNull();
    fireEvent.click(within(live).getByRole("button", { name: "End setup" }));
    await waitFor(() =>
      expect(dismissSetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1"),
    );
  });

  it("decides again on the Lead's update when the part didn't change", async () => {
    state.proposal = liveProposal();
    const replaced =
      "This setup was replaced by a newer proposal from the Lead; review that one instead";
    vi.mocked(applySetupProposal)
      .mockImplementationOnce(async () => {
        // The Lead's next round lands first, with this role unchanged.
        state.proposal = liveProposal({ id: "setup-2" });
        throw new Error(replaced);
      })
      .mockImplementationOnce(async () => ({
        id: "setup-2",
        applied: 1,
        failed: 0,
        results: [{ item: "role", name: "Backend Engineer", status: "applied" }],
        notified: true,
      }));
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Accept Backend Engineer" }));
    await waitFor(() => expect(applySetupProposal).toHaveBeenCalledTimes(2));
    expect(vi.mocked(applySetupProposal).mock.calls[1]?.[1]).toBe("setup-2");
    expect(within(live).queryByRole("alert")).toBeNull();
  });

  it("asks to check a part again when the Lead's update changed it", async () => {
    state.proposal = liveProposal();
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => {
      const [engineer, reviewer] = liveProposal().roles;
      state.proposal = liveProposal({
        id: "setup-2",
        roles: [{ ...engineer, instructions: "You own the API and the jobs." }, reviewer],
      });
      throw new Error("This setup was replaced by a newer proposal from the Lead");
    });
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Accept Backend Engineer" }));
    expect(await within(live).findByRole("alert")).toHaveTextContent(
      "The Lead just updated Backend Engineer. Check it, then decide again.",
    );
    expect(applySetupProposal).toHaveBeenCalledOnce();
  });

  it("doesn't decide again on an owner's copy that replaced the live setup", async () => {
    state.proposal = liveProposal();
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => {
      // An import from another tab replaced it, with the same role in it.
      state.proposal = liveProposal({
        id: "setup-2",
        proposed_by: { user_id: "owner", session_id: null },
      });
      throw new Error("This setup was replaced by a newer proposal from the Lead");
    });
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Accept Backend Engineer" }));
    expect(await within(live).findByRole("alert")).toHaveTextContent(
      "The Lead just updated Backend Engineer. Check it, then decide again.",
    );
    expect(applySetupProposal).toHaveBeenCalledOnce();
  });

  it("edits a role's name and persona, then accepts it as edited", async () => {
    state.proposal = liveProposal();
    keepPending();
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Edit Backend Engineer" }));
    fireEvent.change(within(live).getByLabelText("Backend Engineer name"), {
      target: { value: "API Engineer" },
    });
    fireEvent.change(within(live).getByLabelText("Backend Engineer persona"), {
      target: { value: "You own the API." },
    });
    fireEvent.click(within(live).getByRole("button", { name: "Accept edited Backend Engineer" }));
    await waitFor(() =>
      expect(applySetupProposal).toHaveBeenCalledExactlyOnceWith("p1", "setup-1", {
        roles: ["Backend Engineer"],
        description: false,
        mandate: false,
        stages: false,
        names: { "Backend Engineer": "API Engineer" },
        instructions: { "Backend Engineer": "You own the API." },
      }),
    );
  });

  it("edits the mandate and the stages as text", async () => {
    state.proposal = liveProposal({
      stages: {
        stages: [
          { id: "open", name: "Open" },
          { id: "design", name: "Design", instructions: "Plan first." },
        ],
      },
    });
    keepPending(2);
    renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Edit Mandate" }));
    fireEvent.change(within(live).getByLabelText("Mandate text"), {
      target: { value: "## Goal\nShip it weekly." },
    });
    fireEvent.click(within(live).getByRole("button", { name: "Accept edited Mandate" }));
    await waitFor(() =>
      expect(vi.mocked(applySetupProposal).mock.calls.at(-1)?.[2]).toMatchObject({
        mandate: true,
        mandate_text: "## Goal\nShip it weekly.",
      }),
    );
    fireEvent.click(within(live).getByRole("button", { name: "Edit Stages" }));
    fireEvent.change(within(live).getByLabelText("Stage 2 name"), { target: { value: "Plan" } });
    // A blank stage name can't be accepted.
    fireEvent.change(within(live).getByLabelText("Stage 1 name"), { target: { value: " " } });
    expect(within(live).getByRole("button", { name: "Accept edited Stages" })).toBeDisabled();
    fireEvent.change(within(live).getByLabelText("Stage 1 name"), { target: { value: "Inbox" } });
    fireEvent.click(within(live).getByRole("button", { name: "Accept edited Stages" }));
    await waitFor(() =>
      expect(vi.mocked(applySetupProposal).mock.calls.at(-1)?.[2]).toMatchObject({
        stages: true,
        stages_document: {
          stages: [
            { id: "open", name: "Inbox", instructions: "" },
            { id: "design", name: "Plan", instructions: "Plan first." },
          ],
        },
      }),
    );
  });

  it("keeps a draft through the Lead's update, and drops it on Cancel", async () => {
    state.proposal = liveProposal();
    const client = renderBanner();
    const live = await screen.findByTestId("live-setup");
    fireEvent.click(within(live).getByRole("button", { name: "Edit Mandate" }));
    fireEvent.change(within(live).getByLabelText("Mandate text"), {
      target: { value: "## Goal\nMy own words." },
    });
    // The Lead's next round arrives while the owner is editing.
    state.proposal = liveProposal({ id: "setup-2" });
    await client.invalidateQueries({ queryKey: ["project", "p1", "setup-proposal"] });
    expect(await within(live).findByLabelText("Mandate text")).toHaveValue(
      "## Goal\nMy own words.",
    );
    fireEvent.click(within(live).getByRole("button", { name: "Cancel" }));
    fireEvent.click(within(live).getByRole("button", { name: "Edit Mandate" }));
    expect(within(live).getByLabelText("Mandate text")).toHaveValue(
      "## Goal\nShip it.\n\n## Approvals\nYou approve merges.",
    );
  });

  it("previews each part by what it adds", () => {
    // The mandate: how many lines change, then the first added rule, without its marks.
    expect(
      mandateChangePreview(
        "## Goal\nShip.",
        "## Goal\nShip.\n\n## Approvals\n- Merges need your OK.",
      ),
    ).toBe("+3 lines · Merges need your OK.");
    expect(mandateChangePreview("## Goal\nShip.", "## Goal\nShip.")).toBe(
      "No change to the current mandate",
    );
    expect(mandateChangePreview("## Goal", "")).toBe("Clears the mandate");
    // Stages in order, marking the ones the board doesn't have yet.
    expect(
      stagesPreview(
        [
          { id: "open", name: "Open" },
          { id: "design", name: "Design" },
          { id: "done", name: "Done" },
        ],
        new Set(["open", "done"]),
      ),
    ).toBe("Open → Design (new) → Done");
    // The description's first line of prose, as plain text.
    expect(firstPlainLine("\n## Mission\nShip the export.")).toBe("Ship the export.");
    expect(firstPlainLine("## Mission")).toBe("Mission");
  });
});

/** The next *times* accepts leave the rest of the live setup pending, as the real route does. */
function keepPending(times = 1) {
  for (let index = 0; index < times; index += 1)
    vi.mocked(applySetupProposal).mockImplementationOnce(async () => ({
      id: "setup-1",
      applied: 1,
      failed: 0,
      results: [],
      notified: true,
    }));
}

/** The Lead's live setup: two roles and a mandate, proposed by its session. */
function liveProposal(overrides: Partial<SetupProposal> = {}): SetupProposal {
  return proposal({
    reason: "Setting up with you.",
    mandate: "## Goal\nShip it.\n\n## Approvals\nYou approve merges.",
    stages: null,
    proposed_by: { user_id: null, session_id: "lead" },
    ...overrides,
  });
}
