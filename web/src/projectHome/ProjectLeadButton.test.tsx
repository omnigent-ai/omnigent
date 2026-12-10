// Lead actions stay responsive and isolated while project-scoped identity reads overlap.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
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

function Harness({ projectId }: { projectId: "alpha" | "beta" }) {
  return (
    <TooltipProvider>
      <ProjectLeadButton projectId={projectId} />
      <LocationProbe />
    </TooltipProvider>
  );
}

let resolveAlpha: (result: {
  isError: boolean;
  data: { data: (typeof mocks.leads)[keyof typeof mocks.leads][] };
}) => void;
let resolveBeta: typeof resolveAlpha;

beforeEach(() => {
  mocks.refetchAlpha.mockImplementation(
    () =>
      new Promise((resolve) => {
        resolveAlpha = resolve;
      }),
  );
  mocks.refetchBeta.mockImplementation(
    () =>
      new Promise((resolve) => {
        resolveBeta = resolve;
      }),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("opens a cached project's Lead without waiting for the previous project's refresh", async () => {
  const view = render(
    <MemoryRouter initialEntries={["/projects/Alpha"]}>
      <Harness projectId="alpha" />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Lead Alpha" }));
  expect(mocks.refetchAlpha).toHaveBeenCalledOnce();

  view.rerender(
    <MemoryRouter initialEntries={["/projects/Beta"]}>
      <Harness projectId="beta" />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Lead Beta" }));
  expect(mocks.refetchBeta).toHaveBeenCalledOnce();

  view.rerender(
    <MemoryRouter initialEntries={["/projects/Alpha"]}>
      <Harness projectId="alpha" />
    </MemoryRouter>,
  );
  await act(async () => {
    resolveAlpha({ isError: false, data: { data: [mocks.leads.alpha] } });
  });
  expect(screen.getByTestId("location")).not.toHaveTextContent("session=");

  view.rerender(
    <MemoryRouter initialEntries={["/projects/Beta"]}>
      <Harness projectId="beta" />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Lead Beta" }));
  expect(mocks.refetchBeta).toHaveBeenCalledOnce();

  await act(async () => {
    resolveBeta({ isError: false, data: { data: [mocks.leads.beta] } });
  });
  expect(screen.getByTestId("location")).toHaveTextContent("?session=session-beta");
});
