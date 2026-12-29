// Tests for the stale-automations tip on the Automations page: which automations it lists,
// the per-row pause, and how a dismissal persists per viewer and server.

import { cleanup, fireEvent, render, screen, waitFor, within, act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StaleAutomationsBanner } from "./StaleAutomationsBanner";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { MemoryRouter } from "react-router-dom";
import { showToast } from "@/components/ui/toast";
import { useViewerId } from "@/hooks/useViewerId";
import * as hooks from "@/hooks/useScheduledTasks";
import { ScheduledTaskApiError, type ScheduledTask } from "@/lib/scheduledTasksApi";
import { setOmnigentHostConfig } from "@/lib/host";

vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: vi.fn() }));
vi.mock("@/hooks/useScheduledTasks", () => ({ useUpdateScheduledTask: vi.fn() }));

const DAY = 24 * 60 * 60;
const NOW = new Date("2026-03-10T12:00:00Z");
const NOW_SECONDS = Math.floor(NOW.getTime() / 1000);
const STORAGE_PREFIX = "omnigent:stale-automations-tip-dismissed:v1:";

function task(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: "st_1",
    name: "Nightly triage",
    prompt: "Triage",
    rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    ownerUserId: "viewer-1",
    agentId: "ag_1",
    timezone: "UTC",
    createdAt: NOW_SECONDS - 400 * DAY,
    updatedAt: NOW_SECONDS - 400 * DAY,
    modelOverride: null,
    reasoningEffort: null,
    permissionMode: null,
    mcpServices: [],
    sessionMode: "new",
    sessionId: null,
    workspace: null,
    hostId: null,
    executionTarget: "connected_host",
    projectId: null,
    state: "active",
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    nextRunAt: null,
    lastAccessedAt: NOW_SECONDS - 20 * DAY,
    viewerRole: "owner",
    ...overrides,
  };
}

const STALE_INFO: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  features: { automation_stale_tips: true, automations_v2: true },
};

const mutateAsync = vi.fn();

function renderBanner(tasks: ScheduledTask[], info: ServerInfo = STALE_INFO, now = NOW) {
  const ui = (list: ScheduledTask[]) => (
    <CapabilitiesProvider info={info}>
      <MemoryRouter>
        <RoutingProvider value={basenamedRouting("")}>
          <StaleAutomationsBanner tasks={list} now={now} />
        </RoutingProvider>
      </MemoryRouter>
    </CapabilitiesProvider>
  );
  const view = render(ui(tasks));
  return { ...view, rerenderTasks: (list: ScheduledTask[]) => view.rerender(ui(list)) };
}

function pauseButton(name: string): HTMLButtonElement {
  return screen.getByRole("button", { name: `Pause ${name}` }) as HTMLButtonElement;
}

beforeEach(() => {
  localStorage.clear();
  mutateAsync.mockReset();
  mutateAsync.mockResolvedValue(undefined);
  vi.mocked(showToast).mockReset();
  vi.mocked(useViewerId).mockReturnValue("viewer-1");
  vi.mocked(hooks.useUpdateScheduledTask).mockReturnValue({
    mutateAsync,
  } as unknown as ReturnType<typeof hooks.useUpdateScheduledTask>);
  setOmnigentHostConfig({});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("visibility", () => {
  it("stays hidden when the feature flag is off", () => {
    renderBanner([task()], { ...STALE_INFO, features: { automations_v2: true } });
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });

  it("stays hidden when nothing is stale", () => {
    renderBanner([task({ lastAccessedAt: NOW_SECONDS - DAY })]);
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });

  it("stays hidden until the viewer is known", () => {
    vi.mocked(useViewerId).mockReturnValue(null);
    renderBanner([task()]);
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });

  it("lists only active, owned automations that are stale, oldest first", () => {
    renderBanner([
      task({ id: "newer", name: "Newer", lastAccessedAt: NOW_SECONDS - 15 * DAY }),
      task({ id: "older", name: "Older", lastAccessedAt: NOW_SECONDS - 40 * DAY }),
      task({ id: "paused", name: "Paused one", state: "paused" }),
      task({ id: "shared", name: "Shared one", viewerRole: "viewer" }),
      task({ id: "fresh", name: "Fresh one", lastAccessedAt: NOW_SECONDS - DAY }),
    ]);
    const banner = screen.getByTestId("stale-automations-banner");
    const rows = within(banner).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual(
      expect.arrayContaining([expect.stringContaining("Older")]),
    );
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Older");
    expect(rows[0]).toHaveTextContent("Last accessed 5 weeks ago");
    expect(rows[1]).toHaveTextContent("Newer");
  });

  it("words the note for one automation and for several", () => {
    const { rerenderTasks } = renderBanner([task({ name: "Solo" })]);
    expect(screen.getByTestId("stale-automations-banner")).toHaveTextContent(
      "This active automation hasn’t been accessed in over 2 weeks.",
    );
    rerenderTasks([task({ name: "Solo" }), task({ id: "st_2", name: "Duo" })]);
    expect(screen.getByTestId("stale-automations-banner")).toHaveTextContent(
      "These active automations haven’t been accessed in over 2 weeks.",
    );
  });

  it("is labelled by its heading and is not an alert", () => {
    renderBanner([task()]);
    const banner = screen.getByTestId("stale-automations-banner");
    expect(banner.tagName).toBe("SECTION");
    expect(banner).toHaveAccessibleName("Unused automations");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("links each name to its detail page when detail pages are on", () => {
    renderBanner([task({ id: "st 1" })]);
    expect(screen.getByRole("link", { name: "Nightly triage" })).toHaveAttribute(
      "href",
      "/tasks/st%201",
    );
  });

  it("shows the name without a link when detail pages are off", () => {
    renderBanner([task()], { ...STALE_INFO, features: { automation_stale_tips: true } });
    expect(screen.queryByRole("link", { name: "Nightly triage" })).toBeNull();
    expect(screen.getByText("Nightly triage")).toBeInTheDocument();
  });
});

describe("pause", () => {
  it("pauses only the clicked automation with an explicit paused state", async () => {
    renderBanner([
      task({ id: "a", name: "Alpha" }),
      task({ id: "b", name: "Beta", lastAccessedAt: NOW_SECONDS - 30 * DAY }),
    ]);
    fireEvent.click(pauseButton("Beta"));

    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(mutateAsync).toHaveBeenCalledWith({ id: "b", input: { state: "paused" } });
    await waitFor(() => expect(showToast).toHaveBeenCalledWith('Paused "Beta"'));
  });

  it("disables only the pausing row's button while its request is in flight", async () => {
    const finish: Record<string, () => void> = {};
    mutateAsync.mockImplementation(
      ({ id }: { id: string }) =>
        new Promise<void>((resolve) => {
          finish[id] = resolve;
        }),
    );
    renderBanner([task({ id: "a", name: "Alpha" }), task({ id: "b", name: "Beta" })]);

    fireEvent.click(pauseButton("Alpha"));
    fireEvent.click(pauseButton("Beta"));
    expect(mutateAsync).toHaveBeenCalledTimes(2);
    expect(pauseButton("Alpha")).toBeDisabled();
    expect(pauseButton("Beta")).toBeDisabled();

    await act(async () => {
      finish.b();
    });
    await waitFor(() => expect(pauseButton("Beta")).toBeEnabled());
    expect(pauseButton("Alpha")).toBeDisabled();

    await act(async () => {
      finish.a();
    });
    await waitFor(() => expect(pauseButton("Alpha")).toBeEnabled());
  });

  it("reports a failed pause and leaves the automation listed", async () => {
    mutateAsync.mockRejectedValueOnce(new ScheduledTaskApiError("Server is busy", 500, null));
    renderBanner([task({ name: "Alpha" })]);
    fireEvent.click(pauseButton("Alpha"));

    await waitFor(() =>
      expect(showToast).toHaveBeenCalledWith("Couldn't pause the automation.", {
        id: "action-failed:Couldn't pause the automation.",
      }),
    );
    expect(pauseButton("Alpha")).toBeEnabled();
  });

  it("drops an automation from the tip once it's paused and the list refreshes", () => {
    const { rerenderTasks } = renderBanner([task({ id: "a", name: "Alpha" })]);
    rerenderTasks([task({ id: "a", name: "Alpha", state: "paused" })]);
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });
});

describe("show all", () => {
  it("shows five rows with a toggle when more are stale", () => {
    const tasks = Array.from({ length: 7 }, (_, index) =>
      task({
        id: `st_${index}`,
        name: `Automation ${index}`,
        lastAccessedAt: NOW_SECONDS - (20 + index) * DAY,
      }),
    );
    renderBanner(tasks);
    expect(
      within(screen.getByTestId("stale-automations-banner")).getAllByRole("listitem"),
    ).toHaveLength(5);

    fireEvent.click(screen.getByRole("button", { name: "Show all (7)" }));
    expect(
      within(screen.getByTestId("stale-automations-banner")).getAllByRole("listitem"),
    ).toHaveLength(7);

    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(
      within(screen.getByTestId("stale-automations-banner")).getAllByRole("listitem"),
    ).toHaveLength(5);
  });

  it("has no toggle for five or fewer", () => {
    renderBanner([task()]);
    expect(screen.queryByRole("button", { name: /Show all/ })).toBeNull();
  });
});

describe("dismissal", () => {
  it("hides the tip, keeps it closed on reload, and scopes the key to this viewer and server", () => {
    const first = renderBanner([task()]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss tip" }));
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
    first.unmount();

    const stored = Object.keys(localStorage).filter((key) => key.startsWith(STORAGE_PREFIX));
    expect(stored).toHaveLength(1);
    expect(JSON.parse(localStorage.getItem(stored[0]) ?? "[]")).toEqual([
      `st_1:${NOW_SECONDS - 20 * DAY}`,
    ]);

    renderBanner([task()]);
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });

  it("reappears when another automation becomes stale", () => {
    const { rerenderTasks } = renderBanner([task({ id: "a", name: "Alpha" })]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss tip" }));

    rerenderTasks([
      task({ id: "a", name: "Alpha" }),
      task({ id: "b", name: "Beta", lastAccessedAt: NOW_SECONDS - 25 * DAY }),
    ]);
    expect(screen.getByTestId("stale-automations-banner")).toHaveTextContent("Beta");
    expect(screen.getByTestId("stale-automations-banner")).not.toHaveTextContent("Alpha");
  });

  it("reappears when a dismissed automation is opened and goes stale again", () => {
    const { rerenderTasks } = renderBanner([task({ lastAccessedAt: NOW_SECONDS - 20 * DAY })]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss tip" }));

    // Opened again, so it is no longer stale and the tip has nothing to show.
    rerenderTasks([task({ lastAccessedAt: NOW_SECONDS - DAY })]);
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
    // Left alone for another two weeks: a new stale cohort, so the tip returns.
    rerenderTasks([task({ lastAccessedAt: NOW_SECONDS - 16 * DAY })]);
    expect(screen.getByTestId("stale-automations-banner")).toBeInTheDocument();
  });

  it("still dismisses when localStorage throws, for this mount", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    renderBanner([task()]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss tip" }));
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });

  it("follows a dismissal made in another tab", () => {
    // Learn the storage key this tab writes, then start over as the other tab would see it.
    const first = renderBanner([task()]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss tip" }));
    const key = Object.keys(localStorage).find((k) => k.startsWith(STORAGE_PREFIX));
    expect(key).toBeDefined();
    first.unmount();
    localStorage.clear();

    renderBanner([task()]);
    expect(screen.getByTestId("stale-automations-banner")).toBeInTheDocument();
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key,
          newValue: JSON.stringify([`st_1:${NOW_SECONDS - 20 * DAY}`]),
        }),
      );
    });
    expect(screen.queryByTestId("stale-automations-banner")).toBeNull();
  });
});
