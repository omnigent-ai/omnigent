import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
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
    useProjectMandate: () => ({ data: mocks.project, isPending: false }),
    usePendingMandateProposals: () =>
      mocks.project && original.canEditMandate(mocks.project, mocks.viewer)
        ? (mocks.project.mandate_proposals?.length ?? 0)
        : 0,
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

const RULES = "/projects/project?tab=rules";
const STAGES = `${RULES}&section=stages`;

function renderRules(path = RULES) {
  render(
    <MemoryRouter initialEntries={[path]}>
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
  it("shows one section at a time, picked from the side list", () => {
    renderRules();
    expect(screen.getByRole("heading", { name: "How this project works" })).toBeTruthy();
    const nav = within(screen.getByRole("navigation", { name: "Rules sections" }));
    expect(nav.getAllByRole("link").map((link) => link.textContent)).toEqual([
      "Mandate",
      "Stages",
      "Who approves what",
      "People",
      "Advanced",
    ]);
    // The first section needs no parameter; the others name themselves, keeping the tab.
    expect(nav.getByRole("link", { name: "Mandate" })).toHaveAttribute("href", RULES);
    expect(nav.getByRole("link", { name: "Stages" })).toHaveAttribute("href", STAGES);
    expect(nav.getByRole("link", { name: "Mandate" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByTestId("project-rules-mandate")).toHaveTextContent("Only change docs/.");
    expect(screen.queryByTestId("project-rules-stages")).toBeNull();

    fireEvent.click(nav.getByRole("link", { name: "Stages" }));
    expect(screen.queryByTestId("project-rules-mandate")).toBeNull();
    expect(nav.getByRole("link", { name: "Stages" })).toHaveAttribute("aria-current", "page");
    expect(nav.getByRole("link", { name: "Mandate" })).not.toHaveAttribute("aria-current");
    const stages = screen.getAllByTestId("project-rules-stage").map((row) => row.textContent);
    expect(stages[0]).toContain("1. Pending");
    expect(stages[1]).toContain("2. Verified");
    expect(stages[1]).toContain("Attach a demo.");

    fireEvent.click(nav.getByRole("link", { name: "Who approves what" }));
    expect(screen.queryByTestId("project-rules-stages")).toBeNull();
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
    expect(screen.getByTestId("approvers-section")).toBeTruthy();

    fireEvent.click(nav.getByRole("link", { name: "People" }));
    expect(screen.getByTestId("sharing-section")).toBeTruthy();
    expect(screen.getByTestId("transfer-section")).toBeTruthy();
    expect(screen.queryByTestId("approvers-section")).toBeNull();

    fireEvent.click(nav.getByRole("link", { name: "Advanced" }));
    expect(screen.queryByTestId("sharing-section")).toBeNull();
    fireEvent.click(screen.getByTestId("project-rules-session-defaults"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Session defaults dialog");
    expect(mocks.settings).toHaveBeenLastCalledWith(
      expect.objectContaining({ open: true, defaultsOnly: true }),
    );
  });

  it("opens the section a link names, and the first for one it doesn't know", () => {
    renderRules(`${RULES}&section=people`);
    expect(screen.getByTestId("sharing-section")).toBeTruthy();
    expect(screen.queryByTestId("project-rules-mandate")).toBeNull();
    cleanup();
    renderRules(`${RULES}&section=nowhere`);
    expect(screen.getByTestId("project-rules-mandate")).toBeTruthy();
  });

  it("starts a new section at the top of the content box", () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    render(
      <MemoryRouter initialEntries={[RULES]}>
        <div data-testid="app-shell" style={{ overflow: "hidden" }}>
          <div data-testid="content-scroll" style={{ overflowY: "auto" }}>
            <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, project_mandate: true }}>
              <ProjectRules projectName="Payments" />
            </CapabilitiesProvider>
          </div>
        </div>
      </MemoryRouter>,
    );
    const content = screen.getByTestId("content-scroll");
    const scrollTo = vi.fn();
    content.scrollTo = scrollTo;
    expect(scrollTo).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("link", { name: "Advanced" }));

    expect(screen.getByTestId("project-rules-advanced")).toBeTruthy();
    expect(scrollTo).toHaveBeenCalledWith({ top: 0 });
    // Only the content box moves, never the app's outer layout.
    expect(scrollIntoView).not.toHaveBeenCalled();
    scrollIntoView.mockRestore();
  });

  it("marks the Mandate for someone who can review its proposed changes", () => {
    renderRules(STAGES);
    expect(screen.getByRole("link", { name: "Mandate" })).toBeTruthy();
    cleanup();
    mocks.project = { ...mocks.project!, shared: false };
    renderRules(STAGES);
    expect(screen.getByRole("link", { name: "Mandate, 1 proposed change" })).toBeTruthy();
  });

  it("shows a member the mandate read-only, with proposals waiting on someone else", () => {
    renderRules();
    const mandate = screen.getByTestId("project-rules-mandate");
    expect(within(mandate).getByTestId("project-rules-mandate-open")).toHaveTextContent("View");
    expect(mandate).toHaveTextContent("Only the owner or a product approver can change it");
    expect(screen.getByTestId("project-rules-mandate-pending")).toHaveTextContent(
      "1 proposed change waiting for the owner or a product approver.",
    );
    expect(screen.queryByTestId("project-rules-mandate-review")).toBeNull();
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

  it("marks the review stage, and warns when the Reviewer has none", () => {
    mocks.stages = [
      TWO_STAGES[0],
      { id: "review", name: "Agent review", instructions: "", is_complete: false },
      TWO_STAGES[1],
    ];
    mocks.reviewStageId = "review";
    mocks.identities = [{ name: "Reviewer" }];
    renderRules(STAGES);
    expect(screen.getByTestId("project-rules-review-stage").closest("li")).toHaveTextContent(
      "Agent review",
    );
    // Narrow rows show the tags by the name and wide rows in their own column; each is read.
    for (const tag of [
      ...screen.getAllByText("Review stage"),
      ...screen.getAllByText("Ends · Done"),
    ])
      expect(tag.closest("[aria-hidden]")).toBeNull();
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
    cleanup();

    mocks.reviewStageId = null;
    renderRules(STAGES);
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
    renderRules(STAGES);
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
    cleanup();
    mocks.identities = [{ name: "Reviewer" }];
    mocks.reviewStageId = undefined;
    renderRules(STAGES);
    expect(screen.queryByTestId("project-rules-review-warning")).toBeNull();
  });

  it("opens the existing stage editor for the owner", () => {
    mocks.project = { ...mocks.project!, shared: false };
    renderRules(STAGES);
    fireEvent.click(screen.getByTestId("project-rules-stages-edit"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Stages dialog");
  });

  it("shows a shared member the stages read-only, and a product approver the editor", () => {
    renderRules(STAGES);
    expect(screen.queryByTestId("project-rules-stages-edit")).toBeNull();
    expect(screen.getByTestId("project-rules-stages")).toHaveTextContent(
      "Only the owner or a product approver can change them.",
    );
    cleanup();

    mocks.project = { ...mocks.project!, config: { product_approvers: [mocks.viewer!] } };
    renderRules(STAGES);
    expect(screen.getByTestId("project-rules-stages-edit")).toBeTruthy();
  });
});
