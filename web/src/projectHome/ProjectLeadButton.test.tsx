// Lead actions stay responsive and isolated while project-scoped identity reads overlap.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { Link, MemoryRouter, Route, Routes, useLocation, useParams } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ProjectLeadButton } from "./ProjectLeadButton";

const mocks = vi.hoisted(() => ({
  leads: {
    alpha: {
      id: "lead-alpha",
      name: "Lead Alpha",
      is_lead: true,
      active_session_id: "session-alpha",
    },
    beta: {
      id: "lead-beta",
      name: "Lead Beta",
      is_lead: true,
      active_session_id: "session-beta",
    },
  },
  refetchAlpha: vi.fn(),
  refetchBeta: vi.fn(),
}));

vi.mock("./useFactoryLead", () => ({
  useFactoryLead: (projectId: "alpha" | "beta") => ({
    lead: mocks.leads[projectId],
    refetch: projectId === "alpha" ? mocks.refetchAlpha : mocks.refetchBeta,
  }),
}));

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function Harness() {
  const { projectId } = useParams();
  if (projectId !== "alpha" && projectId !== "beta") return null;
  return (
    <TooltipProvider>
      <Link to="/projects/alpha">Alpha</Link>
      <Link to="/projects/beta">Beta</Link>
      <ProjectLeadButton projectId={projectId} />
      <LocationProbe />
    </TooltipProvider>
  );
}

interface RefetchResult {
  isError: boolean;
  data: { data: (typeof mocks.leads)[keyof typeof mocks.leads][] };
}

let resolveAlpha: ((result: RefetchResult) => void)[];

beforeEach(() => {
  resolveAlpha = [];
  mocks.refetchAlpha.mockImplementation(
    () =>
      new Promise((resolve) => {
        resolveAlpha.push(resolve);
      }),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("abandons a pending Lead open after leaving and returning to its project", async () => {
  render(
    <MemoryRouter initialEntries={["/projects/alpha"]}>
      <Routes>
        <Route path="/projects/:projectId" element={<Harness />} />
      </Routes>
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Open Lead Alpha chat" }));
  expect(mocks.refetchAlpha).toHaveBeenCalledOnce();

  fireEvent.click(screen.getByRole("link", { name: "Beta" }));
  fireEvent.click(screen.getByRole("link", { name: "Alpha" }));
  fireEvent.click(screen.getByRole("button", { name: "Open Lead Alpha chat" }));
  expect(mocks.refetchAlpha).toHaveBeenCalledTimes(2);

  await act(async () => {
    resolveAlpha[0]({ isError: false, data: { data: [mocks.leads.alpha] } });
  });
  expect(screen.getByTestId("location")).not.toHaveTextContent("session=");

  fireEvent.click(screen.getByRole("button", { name: "Open Lead Alpha chat" }));
  expect(mocks.refetchAlpha).toHaveBeenCalledTimes(2);

  await act(async () => {
    resolveAlpha[1]({ isError: false, data: { data: [mocks.leads.alpha] } });
  });
  expect(screen.getByTestId("location")).toHaveTextContent("?session=session-alpha");
});
