// The Factory project's Automations panel: which automations it lists, the row's actions for an
// owner and none for a viewer, and its loading, empty and error states. The scheduled-tasks API
// is mocked; the hooks under it run for real, so paging and mutations are the code under test.

import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { showToast } from "@/components/ui/toast";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import * as api from "@/lib/scheduledTasksApi";
import {
  FactoryProjectAutomations,
  automationsFiledUnder,
  useUnavailableProjectTools,
} from "./FactoryProjectAutomations";

vi.mock("@/lib/scheduledTasksApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listScheduledTasks: vi.fn(),
  listSharedScheduledTasks: vi.fn(),
  updateScheduledTask: vi.fn(),
  runScheduledTaskNow: vi.fn(),
}));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
// The setup dialog is heavy and lazy-loaded; the test only needs to see the project it was given.
vi.mock("@/components/scheduled/CreateScheduledTaskDialog", () => ({
  CreateScheduledTaskDialog: ({
    initialProject,
  }: {
    initialProject?: { id: string; name: string };
  }) => (
    <section aria-label="Automation setup">
      Set up in {initialProject?.name} ({initialProject?.id})
    </section>
  ),
}));

const PROJECT_ID = "proj_1";
const SERVER: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  scheduled_task_projects: true,
  scheduled_task_shared_with_me: true,
  features: { automations_v2: true },
};

function task(overrides: Partial<api.ScheduledTask> = {}): api.ScheduledTask {
  return {
    id: "st_own",
    name: "Daily report",
    prompt: "Write the daily report",
    rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    ownerUserId: "alice@example.com",
    agentId: "ag_1",
    timezone: "UTC",
    createdAt: 1,
    updatedAt: 2,
    modelOverride: null,
    reasoningEffort: null,
    permissionMode: null,
    mcpServices: [],
    sessionMode: "new",
    sessionId: null,
    workspace: null,
    hostId: null,
    executionTarget: "connected_host",
    projectId: PROJECT_ID,
    state: "active",
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    nextRunAt: null,
    ...overrides,
  };
}

/** A viewer's copy of an automation shared by Bob. */
function sharedTask(id: string, name: string): api.ScheduledTask {
  return task({
    id,
    name,
    ownerUserId: "bob@example.com",
    ownerDisplayName: "Bob",
    viewerRole: "viewer",
  });
}

function serve({
  own = [],
  shared = [],
}: {
  own?: api.ScheduledTask[];
  shared?: api.ScheduledTask[];
}) {
  vi.mocked(api.listScheduledTasks).mockResolvedValue(own);
  vi.mocked(api.listSharedScheduledTasks).mockResolvedValue({ tasks: shared, nextCursor: null });
}

/** Shows the route the panel last navigated to, so a row's links can be checked. */
function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}</output>;
}

function renderPanel({
  info = SERVER,
  owner = true,
}: { info?: ServerInfo | "loading"; owner?: boolean } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={info}>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <FactoryProjectAutomations
              projectId={PROJECT_ID}
              projectName="Payments"
              owner={owner}
              focusOnOpen={false}
              onClose={() => {}}
            />
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

/** Opens a row's ⋯ menu, as the Automations page's tests do. */
function openActions(row: HTMLElement) {
  fireEvent.pointerDown(within(row).getByTestId("task-row-menu"), { button: 0 });
}

beforeEach(() => {
  vi.mocked(api.listScheduledTasks).mockReset();
  vi.mocked(api.listSharedScheduledTasks).mockReset();
  vi.mocked(api.updateScheduledTask).mockReset();
  vi.mocked(api.runScheduledTaskNow).mockReset();
  vi.mocked(showToast).mockReset();
});
afterEach(cleanup);

describe("automationsFiledUnder", () => {
  it("keeps the tasks filed under the project, each once, in list order", () => {
    const here = task({ id: "a" });
    const elsewhere = task({ id: "b", projectId: "proj_2" });
    const unfiled = task({ id: "c", projectId: null });
    const again = task({ id: "a" });
    expect(
      automationsFiledUnder(PROJECT_ID, [
        [here, elsewhere, unfiled],
        [again, task({ id: "d" })],
      ]),
    ).toEqual([here, task({ id: "d" })]);
  });
});

describe("FactoryProjectAutomations", () => {
  it("lists only the automations filed under this project", async () => {
    serve({
      own: [
        task({ id: "st_here", name: "Here" }),
        task({ id: "st_other", name: "Elsewhere", projectId: "proj_2" }),
        task({ id: "st_unfiled", name: "Unfiled", projectId: null }),
      ],
    });
    renderPanel();
    const rows = await screen.findAllByTestId("factory-automation-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByRole("button", { name: "Open Here" })).toBeInTheDocument();
    expect(screen.queryByText("Elsewhere")).toBeNull();
    expect(screen.queryByText("Unfiled")).toBeNull();
  });

  it("gives an owner's row an actions menu, and a shared row the owner's name and no actions", async () => {
    serve({
      own: [task({ id: "st_own", name: "Mine" })],
      shared: [sharedTask("st_shared", "Theirs")],
    });
    renderPanel();
    const [mine, theirs] = await screen.findAllByTestId("factory-automation-row");
    expect(within(mine).getByTestId("task-row-menu")).toBeInTheDocument();
    expect(within(theirs).getByText("Shared by Bob")).toBeInTheDocument();
    expect(within(theirs).queryByTestId("task-row-menu")).toBeNull();
  });

  it("pauses an owner's automation from its ⋯ menu", async () => {
    serve({ own: [task({ id: "st_own" })] });
    vi.mocked(api.updateScheduledTask).mockResolvedValue(task({ state: "paused" }));
    renderPanel();
    openActions(await screen.findByTestId("factory-automation-row"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Pause" }));
    await waitFor(() =>
      expect(api.updateScheduledTask).toHaveBeenCalledWith("st_own", { state: "paused" }),
    );
  });

  it.each([
    ["it has started", () => Promise.resolve("run_1"), expect.stringContaining("Run triggered")],
    [
      "a run is already going",
      () => Promise.reject(new api.ScheduledTaskApiError("Already running", 409, null)),
      "This run is already in progress.",
    ],
    [
      "the run couldn't start",
      () => Promise.reject(new Error("offline")),
      "Couldn't start the run",
    ],
  ])(
    "runs an owner's automation from its ⋯ menu, and says when %s",
    async (_case, outcome, toast) => {
      serve({ own: [task({ id: "st_own" })] });
      vi.mocked(api.runScheduledTaskNow).mockImplementation(outcome);
      renderPanel();
      openActions(await screen.findByTestId("factory-automation-row"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Run now" }));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(toast));
      expect(api.runScheduledTaskNow).toHaveBeenCalledWith("st_own");
    },
  );

  it("opens the automation's page from the ⋯ menu's Edit, and offers no Delete", async () => {
    serve({ own: [task({ id: "st_own" })] });
    renderPanel();
    openActions(await screen.findByTestId("factory-automation-row"));
    expect(screen.queryByRole("menuitem", { name: "Delete" })).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/tasks\/st_own$/);
  });

  it("opens a row's automation when its card is chosen, shared rows included", async () => {
    serve({ shared: [sharedTask("st_shared", "Theirs")] });
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Open Theirs" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/tasks\/st_shared$/);
  });

  it("resumes a paused automation, the only one with a Paused pill, and says when that fails", async () => {
    serve({
      own: [
        task({ id: "st_held", name: "Held", state: "paused" }),
        task({ id: "st_live", name: "Live", state: "active", lastRunStatus: "succeeded" }),
      ],
    });
    vi.mocked(api.updateScheduledTask).mockRejectedValue(new Error("offline"));
    renderPanel();
    const [held, live] = await screen.findAllByTestId("factory-automation-row");
    expect(within(held).getByText("Paused")).toBeInTheDocument();
    expect(within(live).queryByText("Paused")).toBeNull();
    expect(within(live).queryByText("Active")).toBeNull();
    expect(within(live).queryByText("Succeeded")).toBeNull();
    openActions(held);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Resume" }));
    await waitFor(() =>
      expect(showToast).toHaveBeenCalledWith("Couldn't resume the automation.", {
        id: "action-failed:Couldn't resume the automation.",
      }),
    );
    expect(api.updateScheduledTask).toHaveBeenCalledWith("st_held", { state: "active" });
  });

  it("loads project-scoped pages only on request, including empty pages with a continuation", async () => {
    vi.mocked(api.listSharedScheduledTasks)
      .mockResolvedValueOnce({ tasks: [sharedTask("st_s1", "First")], nextCursor: "cursor_1" })
      .mockResolvedValueOnce({ tasks: [], nextCursor: "cursor_2" })
      .mockResolvedValueOnce({
        tasks: [sharedTask("st_s2", "Second"), sharedTask("st_s1", "First")],
        nextCursor: "cursor_3",
      })
      .mockResolvedValueOnce({ tasks: [sharedTask("st_s3", "Third")], nextCursor: null });
    vi.mocked(api.listScheduledTasks).mockResolvedValue([]);
    renderPanel();
    await screen.findByRole("button", { name: "Open First" });
    expect(api.listSharedScheduledTasks).toHaveBeenCalledTimes(1);
    const loadNext = async (count: number) => {
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Load more automations" })).toBeEnabled(),
      );
      fireEvent.click(screen.getByRole("button", { name: "Load more automations" }));
      await waitFor(() => expect(api.listSharedScheduledTasks).toHaveBeenCalledTimes(count));
    };
    await loadNext(2);
    await loadNext(3);
    await loadNext(4);
    await screen.findByRole("button", { name: "Open Third" });
    const rows = screen.getAllByTestId("factory-automation-row");
    expect(
      rows.map((row) =>
        within(row)
          .getByRole("button", { name: /^Open / })
          .getAttribute("aria-label"),
      ),
    ).toEqual(["Open First", "Open Second", "Open Third"]);
    expect(vi.mocked(api.listSharedScheduledTasks).mock.calls).toEqual([
      [null, expect.any(AbortSignal), PROJECT_ID],
      ["cursor_1", expect.any(AbortSignal), PROJECT_ID],
      ["cursor_2", expect.any(AbortSignal), PROJECT_ID],
      ["cursor_3", expect.any(AbortSignal), PROJECT_ID],
    ]);
    expect(screen.queryByRole("button", { name: "Load more automations" })).toBeNull();
  });

  it("keeps the rows it has when a later shared page fails, and Try again reads on", async () => {
    let laterPageFails = true;
    vi.mocked(api.listScheduledTasks).mockResolvedValue([]);
    vi.mocked(api.listSharedScheduledTasks).mockImplementation((after) => {
      if (after === null)
        return Promise.resolve({ tasks: [sharedTask("st_s1", "First")], nextCursor: "cursor_1" });
      if (laterPageFails) {
        laterPageFails = false;
        return Promise.reject(new Error("offline"));
      }
      return Promise.resolve({ tasks: [sharedTask("st_s2", "Second")], nextCursor: null });
    });
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Load more automations" }));
    const alert = await screen.findByRole("alert");
    expect(screen.getByRole("button", { name: "Open First" })).toBeInTheDocument();
    expect(screen.queryByText("No automations are filed in this project yet.")).toBeNull();
    // A failed page stops the reading until Try again, rather than retrying on its own.
    await act(() => Promise.resolve());
    expect(vi.mocked(api.listSharedScheduledTasks).mock.calls).toEqual([
      [null, expect.any(AbortSignal), PROJECT_ID],
      ["cursor_1", expect.any(AbortSignal), PROJECT_ID],
    ]);
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "Open Second" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open First" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([
    ["cannot share them", { ...SERVER, scheduled_task_shared_with_me: false }],
    ["has a single user", { ...SERVER, single_user: true }],
  ])("does not ask for shared automations when the server %s", async (_case, info) => {
    serve({ own: [task()] });
    renderPanel({ info });
    await screen.findByTestId("factory-automation-row");
    expect(api.listSharedScheduledTasks).not.toHaveBeenCalled();
  });

  it("says when nothing is filed in the project, and lets its owner set one up", async () => {
    serve({ own: [task({ projectId: null })] });
    renderPanel();
    expect(
      await screen.findByText("No automations are filed in this project yet."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "New automation" }));
    expect(await screen.findByText(`Set up in Payments (${PROJECT_ID})`)).toBeInTheDocument();
  });

  it("lets the owner create another automation with this project preselected", async () => {
    serve({ own: [task()] });
    renderPanel();
    await screen.findByTestId("factory-automation-row");
    fireEvent.click(screen.getByRole("button", { name: "New automation" }));
    expect(await screen.findByText(`Set up in Payments (${PROJECT_ID})`)).toBeInTheDocument();
  });

  it("offers no New automation to a member who does not own the project", async () => {
    serve({ own: [] });
    renderPanel({ owner: false });
    expect(
      await screen.findByText("No automations are filed in this project yet."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New automation" })).toBeNull();
  });

  it("shows a loading state, then an error that Try again clears", async () => {
    vi.mocked(api.listScheduledTasks)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue([task({ name: "Back" })]);
    vi.mocked(api.listSharedScheduledTasks).mockResolvedValue({ tasks: [], nextCursor: null });
    renderPanel();
    expect(screen.getByLabelText("Loading automations")).toBeInTheDocument();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load all of this project’s automations.");
    expect(screen.queryByText("No automations are filed in this project yet.")).toBeNull();
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "Open Back" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows no cost or spend on any row", async () => {
    serve({ own: [task({ maxCostUsd: 12.5 })], shared: [sharedTask("st_s", "Shared")] });
    const { container } = renderPanel();
    await screen.findAllByTestId("factory-automation-row");
    expect(container.textContent).not.toMatch(/\$|cost|spend/i);
  });
});

describe("useUnavailableProjectTools", () => {
  function unavailableFor(info: ServerInfo | "loading") {
    const { result } = renderHook(() => useUnavailableProjectTools(), {
      wrapper: ({ children }) => (
        <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>
      ),
    });
    return [...result.current];
  }

  it("offers Automations when automations are on and the server files them under projects", () => {
    expect(unavailableFor({ ...SERVER, automations_enabled: true })).toEqual([]);
  });

  it("withholds Automations when automations are off", () => {
    expect(unavailableFor({ ...SERVER, automations_enabled: false })).toEqual(["automations"]);
  });

  it("withholds Automations when the server lacks project support", () => {
    expect(unavailableFor({ ...SERVER, scheduled_task_projects: false })).toEqual(["automations"]);
  });

  it("withholds Automations while server info loads", () => {
    expect(unavailableFor("loading")).toEqual(["automations"]);
  });
});
