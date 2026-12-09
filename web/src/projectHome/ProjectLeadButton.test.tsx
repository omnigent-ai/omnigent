import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { isLeadChatOpen, LEAD_CLOSED_HIGHLIGHT_MS, ProjectLeadButton } from "./ProjectLeadButton";

const mocks = vi.hoisted(() => ({
  project: undefined as { id: string; lead_removed?: boolean } | undefined,
  identities: [] as { id: string; name: string; builtin: boolean }[],
}));

vi.mock("./useProjectTickets", () => ({
  useTicketProject: () => ({ projectId: "project-1" }),
}));
vi.mock("./useProjectAgentSession", () => ({
  useProjectRecord: () => ({ data: mocks.project }),
}));
vi.mock("./useProjectIdentities", () => ({
  useProjectIdentities: (projectId: string | null) => ({
    data: projectId ? mocks.identities : undefined,
  }),
}));

function Where() {
  const { pathname, search } = useLocation();
  return <output aria-label="location">{`${pathname}${search}`}</output>;
}

function renderAt(entry: string) {
  const page = (
    <>
      <ProjectLeadButton projectName="Payments" />
      <Where />
    </>
  );
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/projects/:projectName" element={page} />
          <Route path="/projects/:projectName/orchestrator" element={page} />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

const location = () => screen.getByRole("status", { name: "location" }).textContent;

beforeEach(() => {
  mocks.project = { id: "project-1" };
  mocks.identities = [{ id: "orchestrator", name: "Lead", builtin: true }];
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ProjectLeadButton", () => {
  it("names the Lead and opens its chat beside the board in one click", () => {
    renderAt("/projects/project-1?panel=files");
    const button = screen.getByRole("button", { name: "Lead" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(button);
    expect(location()).toBe("/projects/project-1/orchestrator?panel=files");
    expect(screen.getByRole("button", { name: "Lead" })).toHaveAttribute("aria-expanded", "true");
  });

  it("replaces an open ticket or team member's chat with the Lead's", () => {
    renderAt("/projects/project-1?ticket=t-1&persona=s-2");
    fireEvent.click(screen.getByRole("button", { name: "Lead" }));
    expect(location()).toBe("/projects/project-1/orchestrator");
  });

  it("closes the open chat and highlights itself briefly so its place is clear", () => {
    vi.useFakeTimers();
    renderAt("/projects/project-1/orchestrator?tab=summary");
    const button = screen.getByRole("button", { name: "Lead" });
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(button).not.toHaveAttribute("data-highlight");
    fireEvent.click(button);
    expect(location()).toBe("/projects/project-1?tab=summary");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(button).toHaveAttribute("data-highlight", "true");
    act(() => vi.advanceTimersByTime(LEAD_CLOSED_HIGHLIGHT_MS));
    expect(button).not.toHaveAttribute("data-highlight");
  });

  it("uses the Lead's name from the team", () => {
    mocks.identities = [{ id: "orchestrator", name: "Coordinator", builtin: true }];
    renderAt("/projects/project-1");
    expect(screen.getByRole("button", { name: "Coordinator" })).toBeInTheDocument();
  });

  it("is hidden when the project removed its Lead, and until the project loads", () => {
    mocks.project = { id: "project-1", lead_removed: true };
    const { unmount } = renderAt("/projects/project-1");
    expect(screen.queryByTestId("project-lead-button")).toBeNull();
    unmount();
    mocks.project = undefined;
    renderAt("/projects/project-1");
    expect(screen.queryByTestId("project-lead-button")).toBeNull();
  });
});

describe("isLeadChatOpen", () => {
  it("is true only on the Lead's route with no ticket or session panel over it", () => {
    const none = new URLSearchParams();
    expect(isLeadChatOpen("/projects/p/orchestrator", none)).toBe(true);
    expect(isLeadChatOpen("/w/x/projects/p/orchestrator", none)).toBe(true);
    expect(isLeadChatOpen("/projects/p", none)).toBe(false);
    expect(isLeadChatOpen("/projects/orchestrator", none)).toBe(false);
    expect(isLeadChatOpen("/projects/p/orchestrator", new URLSearchParams("ticket=1"))).toBe(false);
    expect(isLeadChatOpen("/projects/p/orchestrator", new URLSearchParams("session=s"))).toBe(
      false,
    );
  });
});
