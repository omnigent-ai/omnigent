// A linked channel shows its watcher's state, and what its last Repair couldn't carry.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as factoryApi from "@/lib/factoryApi";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";

vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: [{ id: "project-1" }] }),
}));

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof factoryApi>()),
  getFactoryOptInSettings: vi.fn(async () => ({ enabled: true, beta_available: true })),
  listSlackLinks: vi.fn(async () => ({
    data: [
      {
        id: "link-1",
        channel_id: "C0STARTING",
        channel_name: "starting",
        team_id: null,
        manager_state: "starting",
        manager_reason: "Starting the Slack manager… Retrying at the next check if it fails.",
        manager_recovery: {
          complete: false,
          since: "2026-12-12T10:00:00Z",
          older: true,
          unknown: ["Slack C0STARTING 1797000000.000100"],
          failed: ["Slack C0STARTING 1797000100.000100"],
        },
      },
    ],
    next_cursor: null,
  })),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

function renderSettings() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { factory: true } }}>
        <MemoryRouter>
          <FactorySlackLinksSettings projectId="project-1" />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("FactorySlackLinksSettings", () => {
  // Guards the new state label and the Repair notice; a reviewer would miss swapped lists
  // because both render the same way.
  it("labels a starting watcher and lists what Repair couldn't carry, apart", async () => {
    renderSettings();
    expect(await screen.findByText("Starting")).toBeInTheDocument();
    expect(screen.getByText(/Starting the Slack manager/)).toBeInTheDocument();
    expect(screen.getByText(/Not a full recovery/)).toBeInTheDocument();
    expect(screen.getByText(/started from 2026-12-12T10:00:00Z/)).toBeInTheDocument();
    expect(screen.getByText(/a message may be forwarded twice/)).toBeInTheDocument();
    const items = (name: string) =>
      within(screen.getByRole("list", { name }))
        .getAllByRole("listitem")
        .map((item) => item.textContent);
    expect(items("Deliveries with an unknown outcome")).toEqual([
      "Slack C0STARTING 1797000000.000100",
    ]);
    expect(items("Refused deliveries")).toEqual(["Slack C0STARTING 1797000100.000100"]);
  });

  it.each(["active", "needs_repair"] as const)("refreshes Starting until %s", async (state) => {
    const list = vi.mocked(factoryApi.listSlackLinks);
    const initial = await list("project-1", null);
    vi.useFakeTimers();
    renderSettings();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(screen.getByText("Starting")).toBeInTheDocument();
    list.mockResolvedValueOnce({
      ...initial,
      data: initial.data.map((link) => ({ ...link, manager_state: state })),
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15050);
    });
    expect(screen.getByText(state === "active" ? "Active" : "Needs repair")).toBeInTheDocument();
    expect(Boolean(screen.queryByRole("button", { name: "Repair #starting" }))).toBe(
      state === "needs_repair",
    );
    const calls = list.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(list).toHaveBeenCalledTimes(calls);
  });
});
