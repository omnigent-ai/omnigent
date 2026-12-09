import { MemoryRouter } from "react-router-dom";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { Project } from "@/lib/projectsApi";
import type * as MandateModule from "./ProjectMandateDialog";
import { ProjectRules } from "./ProjectRules";

const TWO_STAGES = [
  { id: "open", name: "Pending", instructions: "", is_complete: false },
  { id: "done", name: "Verified", instructions: "Attach a demo.", is_complete: true },
];
const mocks = vi.hoisted(() => ({
  project: undefined as Project | undefined,
  viewer: "member@example.com" as string | null,
  settings: vi.fn(),
  stages: undefined as
    { id: string; name: string; instructions: string; is_complete: boolean }[] | undefined,
  reviewStageId: undefined as string | null | undefined,
  identities: [] as { name: string }[],
}));

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => mocks.viewer }));
vi.mock("./useProjectTickets", () => ({
  useTicketProject: () => ({ projectId: "project", projects: { isLoading: false } }),
  useTicketStagesEnabled: () => true,
  useTicketStages: () => ({
    supported: true,
    data: {
      initial_stage_id: "open",
      stages: mocks.stages ?? TWO_STAGES,
      review_stage_id: mocks.reviewStageId,
    },
  }),
}));
vi.mock("./useProjectIdentities", () => ({
  useProjectIdentities: () => ({ data: mocks.identities }),
}));
vi.mock("./ProjectMandateDialog", async (importOriginal) => {
  const original = await importOriginal<typeof MandateModule>();
  return {
    ...original,
    // Counts proposals for viewers who can review them, as the real hook does.
    usePendingMandateProposals: () =>
      mocks.project && original.canEditMandate(mocks.project, mocks.viewer)
        ? (mocks.project.mandate_proposals?.length ?? 0)
        : 0,
    useProjectMandate: () => ({ data: mocks.project, isPending: false }),
    ProjectMandateDialog: () => <div role="dialog">Mandate dialog</div>,
  };
});
vi.mock("./ProjectTicketStagesDialog", () => ({
  ProjectTicketStagesDialog: () => <div role="dialog">Stages dialog</div>,
}));
vi.mock("@/shell/ProjectSharing", () => ({
  ProjectSharingSection: () => <div data-testid="sharing-section" />,
  ProjectProductApproversSection: () => <div data-testid="approvers-section" />,
  ProjectReviewersSection: () => <div data-testid="reviewers-section" />,
  ProjectBoardReadersSection: () => <div data-testid="board-readers-section" />,
}));
vi.mock("@/shell/ProjectTransfer", () => ({
  ProjectTransferSection: () => <div data-testid="transfer-section" />,
}));
vi.mock("@/shell/ProjectSettingsDialog", () => ({
  ProjectSettingsDialog: (props: { open: boolean; defaultsOnly?: boolean }) => {
    mocks.settings(props);
    return props.open ? <div role="dialog">Session defaults dialog</div> : null;
  },
}));

function renderRules(section = "mandate") {
  render(
    <MemoryRouter initialEntries={[`/?tab=rules&section=${section}`]}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, project_mandate: true }}>
        <ProjectRules projectName="Payments" />
      </CapabilitiesProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mocks.viewer = "member@example.com";
  mocks.stages = undefined;
  mocks.reviewStageId = undefined;
  mocks.identities = [];
  mocks.project = {
    id: "project",
    name: "Payments",
    shared: true,
    mandate: "Only change docs/.",
    mandate_proposals: [{ id: "p1", text: "Add a rule.", created_at: 1 }],
    config: { product_approvers: [] },
  } as Project;
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ProjectRules", () => {
  it("gathers the mandate, stages, sign-offs, people and session defaults", () => {
    renderRules();
    expect(screen.getByRole("heading", { name: "Mandate" })).toBeTruthy();
    expect(screen.getByTestId("project-rules-mandate")).toHaveTextContent("Only change docs/.");
    expect(screen.queryByTestId("project-rules-stages")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Stages" }));
    expect(screen.queryByTestId("project-rules-mandate")).toBeNull();
    const stages = screen.getAllByTestId("project-rules-stage").map((row) => row.textContent);
    expect(stages[0]).toContain("1. Pending");
    expect(stages[1]).toContain("2. Verified");
    expect(stages[1]).toContain("Attach a demo.");
    fireEvent.click(screen.getByRole("link", { name: "Who approves what" }));
    const signOffs = screen.getAllByTestId("project-rules-sign-off").map((row) => row.textContent);
    expect(signOffs.map((text) => text?.match(/^[A-Z][a-z]+( approval)?/)?.[0])).toEqual([
      "Review",
      "Product approval",
      "Risk approval",
      "Owner approval",
    ]);
    // The technical label names sit behind a disclosure, still in order.
    const labels = within(screen.getByTestId("project-rules-label-details"))
      .getAllByTestId("project-rules-sign-off-label")
      .map((row) => row.textContent?.match(/approved|product-ok|risk-ok|owner-ok/)?.[0]);
    expect(labels).toEqual(["approved", "product-ok", "risk-ok", "owner-ok"]);
    const nav = within(screen.getByRole("navigation", { name: "Rules sections" }));
    expect(nav.getAllByRole("link").map((link) => link.textContent)).toEqual([
      "Mandate",
      "Stages",
      "Who approves what",
      "Ownership & access",
      "Advanced",
    ]);
    expect(screen.getByTestId("approvers-section")).toBeTruthy();
    fireEvent.click(screen.getByRole("link", { name: "Ownership & access" }));
    expect(screen.getByTestId("sharing-section")).toBeTruthy();

    fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
    fireEvent.click(screen.getByTestId("project-rules-session-defaults"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Session defaults dialog");
    expect(mocks.settings).toHaveBeenLastCalledWith(
      expect.objectContaining({ open: true, defaultsOnly: true }),
    );
  });

  it("scrolls only the content box when a section link is clicked", () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    render(
      <MemoryRouter>
        <div data-testid="app-shell" style={{ overflow: "hidden" }}>
          <div data-testid="content-scroll" style={{ overflowY: "auto" }}>
            <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, project_mandate: true }}>
              <ProjectRules projectName="Payments" />
            </CapabilitiesProvider>
          </div>
        </div>
      </MemoryRouter>,
    );
    const content = screen.getByTestId("project-rules-nav-content");
    content.scrollTop = 240;
    const outerScroll = vi.fn();
    screen.getByTestId("content-scroll").scrollTo = outerScroll;

    fireEvent.click(screen.getByRole("link", { name: "Advanced" }));

    expect(content.scrollTop).toBe(0);
    expect(outerScroll).not.toHaveBeenCalled();
    expect(scrollIntoView).not.toHaveBeenCalled();
    scrollIntoView.mockRestore();
  });

  it("shows a member the mandate read-only, with proposals waiting on someone else", () => {
    renderRules();
    const mandate = screen.getByTestId("project-rules-mandate");
    expect(screen.getByTestId("project-rules-mandate-open")).toHaveTextContent("View");
    expect(mandate).toHaveTextContent("Only the owner or a product approver can change it");
    expect(screen.getByTestId("project-rules-mandate-pending")).toHaveTextContent(
      "1 proposed change waiting for the owner or a product approver.",
    );
    expect(screen.queryByTestId("project-rules-mandate-review")).toBeNull();
  });

  it("opens the proposals at once from a review link", () => {
    mocks.project = { ...mocks.project!, shared: false };
    renderRules("mandate&review=1");
    expect(screen.getByRole("dialog")).toHaveTextContent("Mandate dialog");
  });

  it("lets the owner, or a member who is a product approver, edit the mandate", () => {
    mocks.project = { ...mocks.project!, shared: false };
    renderRules();
    expect(screen.getByTestId("project-rules-mandate-open")).toHaveTextContent("Edit mandate");
    expect(screen.getByTestId("project-rules-mandate-pending")).toHaveTextContent(
      "1 proposed change to the mandate",
    );
    fireEvent.click(screen.getByTestId("project-rules-mandate-review"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Mandate dialog");
    cleanup();

    mocks.project = {
      ...mocks.project!,
      shared: true,
      config: { product_approvers: [mocks.viewer!] },
    };
    renderRules();
    fireEvent.click(screen.getByTestId("project-rules-mandate-open"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Mandate dialog");
  });

  it("marks the Mandate for someone who can review its proposed changes", () => {
    renderRules("stages");
    expect(screen.getByRole("link", { name: "Mandate" })).toBeTruthy();
    cleanup();
    mocks.project = { ...mocks.project!, shared: false };
    renderRules("stages");
    expect(screen.getByRole("link", { name: "Mandate, 1 proposed change" })).toBeTruthy();
  });

  it("marks the review stage, and warns when the Reviewer has none", () => {
    mocks.stages = [
      TWO_STAGES[0],
      { id: "review", name: "Agent review", instructions: "", is_complete: false },
      TWO_STAGES[1],
    ];
    mocks.reviewStageId = "review";
    mocks.identities = [{ name: "Reviewer" }];
    renderRules("stages");
    expect(screen.getByTestId("project-rules-review-stage").closest("li")).toHaveTextContent(
      "Agent review",
    );
    // Screen readers hear every stage tag.
    for (const tag of [screen.getByText("Review stage"), screen.getByText("Ends · Done")])
      expect(tag.closest("[aria-hidden]")).toBeNull();
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
    cleanup();

    mocks.reviewStageId = null;
    renderRules("stages");
    expect(screen.queryByTestId("project-rules-review-stage")).toBeNull();
    expect(screen.getByTestId("project-rules-review-warning")).toHaveTextContent(
      "Tickets never reach the Reviewer",
    );
    expect(screen.getByTestId("project-rules-review-warning")).toHaveTextContent(
      "Ask the owner or a product approver to pick the review stage.",
    );
  });

  it("doesn't warn without a Reviewer, or on servers that don't report a review stage", () => {
    mocks.reviewStageId = null;
    renderRules("stages");
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
    cleanup();
    mocks.identities = [{ name: "Reviewer" }];
    mocks.reviewStageId = undefined;
    renderRules("stages");
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
  });

  it("opens the existing stage editor for the owner", () => {
    mocks.project = { ...mocks.project!, shared: false };
    renderRules("stages");
    fireEvent.click(screen.getByTestId("project-rules-stages-edit"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Stages dialog");
  });

  it("shows a shared member the stages read-only, and a product approver the editor", () => {
    renderRules("stages");
    expect(screen.queryByTestId("project-rules-stages-edit")).toBeNull();
    expect(screen.getByTestId("project-rules-stages")).toHaveTextContent(
      "Only the owner or a product approver can change them.",
    );
    cleanup();

    mocks.project = { ...mocks.project!, config: { product_approvers: [mocks.viewer!] } };
    renderRules("stages");
    expect(screen.getByTestId("project-rules-stages-edit")).toBeTruthy();
  });
});
