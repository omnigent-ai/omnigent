import { ProjectPanelLayout } from "./ProjectPanelLayout";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import type { ProjectAutomation } from "@/lib/scheduledTasksApi";
import { automationHealth, needsAttention, ProjectAutomations } from "./ProjectAutomations";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const INFO = {
  ...SERVER_INFO_OFFLINE_FALLBACK,
  automations_enabled: true,
  scheduled_task_projects: true,
};

function wire(overrides: Record<string, unknown> = {}) {
  return {
    id: "task_1",
    name: "Daily report",
    rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    timezone: "UTC",
    state: "active",
    session_mode: "continue",
    role: "Monitor",
    owner_user_id: "alice@example.com",
    owner_display_name: "Alice",
    can_manage: true,
    last_run_at: 1_800_000_000,
    last_run_status: "succeeded",
    last_run_error_code: null,
    failure_streak: 0,
    overdue: false,
    next_run_at: null,
    spend_7d_usd: 1.25,
    latest_output: null,
    ...overrides,
  };
}

function automation(overrides: Partial<ProjectAutomation> = {}): ProjectAutomation {
  return {
    id: "task_1",
    name: "Daily report",
    rrule: "FREQ=DAILY",
    timezone: "UTC",
    state: "active",
    sessionMode: "continue",
    role: null,
    runsAsRole: false,
    ownerUserId: "alice@example.com",
    ownerDisplayName: "Alice",
    canManage: true,
    lastRunAt: null,
    lastRunStatus: null,
    lastRunErrorCode: null,
    failureStreak: 0,
    overdue: false,
    nextRunAt: null,
    spend7dUsd: 0,
    latestOutput: null,
    ...overrides,
  };
}

function serve(rows: Record<string, unknown>[]) {
  vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
    if (String(url).endsWith("/v1/projects/proj_1/automations"))
      return new Response(JSON.stringify({ object: "list", data: rows }));
    return new Response("{}", { status: 404 });
  });
}

function renderAutomations(inline = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/workspace/projects/Shipping"]}>
        <RoutingProvider value={basenamedRouting("/workspace")}>
          <CapabilitiesProvider info={INFO}>
            {inline ? (
              <ProjectPanelLayout title="Automations" onClose={() => {}}>
                <ProjectAutomations projectId="proj_1" inline />
              </ProjectPanelLayout>
            ) : (
              <ProjectAutomations projectId="proj_1" />
            )}
          </CapabilitiesProvider>
        </RoutingProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());
afterEach(cleanup);

describe("automationHealth", () => {
  it("says why a failing automation is failing and how many times", () => {
    const failing = automation({ failureStreak: 3, lastRunErrorCode: "host_offline" });
    expect(automationHealth(failing)).toMatch(/^Failed 3 runs in a row: /);
    expect(needsAttention(failing)).toBe(true);
  });

  it("flags overdue automations but not paused ones", () => {
    expect(automationHealth(automation({ overdue: true }))).toMatch(/^Overdue/);
    const paused = automation({ state: "paused", overdue: true, failureStreak: 2 });
    expect(automationHealth(paused)).toBe("Paused");
    expect(needsAttention(paused)).toBe(false);
  });
});

describe("ProjectAutomations", () => {
  it("lists the project's automations with role, health and spend", async () => {
    serve([wire(), wire({ id: "task_2", name: "Nightly notes", failure_streak: 1, role: null })]);
    renderAutomations();
    const trigger = await screen.findByRole("button", {
      name: "Automations: 1 needs attention",
    });
    await userEvent.click(trigger);
    const rows = await screen.findAllByTestId("project-automation-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText(/Monitor/)).toBeTruthy();
    expect(within(rows[0]).getByTestId("project-automation-health").textContent).toBe(
      "Last run succeeded",
    );
    expect(within(rows[1]).getByTestId("project-automation-health").textContent).toMatch(
      /^Last run failed/,
    );
    expect(within(rows[0]).getByText(/\/ 7d/)).toBeTruthy();
  });

  it("gives the owner Pause and Run now, and others who manages it", async () => {
    serve([
      wire(),
      wire({ id: "task_2", name: "Bob's digest", can_manage: false, owner_display_name: "Bob" }),
    ]);
    renderAutomations();
    await userEvent.click(await screen.findByRole("button", { name: "Automations" }));
    const [mine, theirs] = await screen.findAllByTestId("project-automation-row");
    expect(within(mine).getByRole("button", { name: /Pause/ })).toBeTruthy();
    expect(within(mine).getByRole("button", { name: /Run now/ })).toBeTruthy();
    expect(within(theirs).queryByRole("button", { name: /Pause/ })).toBeNull();
    expect(within(theirs).getByText("Managed by Bob")).toBeTruthy();
  });

  it("pauses an automation for its owner", async () => {
    serve([wire()]);
    renderAutomations();
    await userEvent.click(await screen.findByRole("button", { name: "Automations" }));
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (String(url).endsWith("/v1/scheduled-tasks/task_1") && init?.method === "PATCH")
        return new Response(JSON.stringify({ ...wire(), state: "paused" }));
      return new Response(JSON.stringify({ data: [wire({ state: "paused" })] }));
    });
    await userEvent.click(await screen.findByRole("button", { name: /Pause/ }));
    await waitFor(() =>
      expect(vi.mocked(authenticatedFetch)).toHaveBeenCalledWith(
        "/v1/scheduled-tasks/task_1",
        expect.objectContaining({ method: "PATCH" }),
      ),
    );
    expect(await screen.findByRole("button", { name: /Resume/ })).toBeTruthy();
  });
});

it("renders automation controls directly in the project sidebar", async () => {
  serve([wire()]);
  renderAutomations(true);
  expect(await screen.findByText("Daily report")).toBeVisible();
  expect(screen.queryByTestId("project-automations-trigger")).toBeNull();
  expect(screen.getByRole("heading", { name: "Automations (1)" })).toBeVisible();
  expect(
    screen.queryByText("Recurring work this project runs, such as a daily report."),
  ).toBeNull();
});
