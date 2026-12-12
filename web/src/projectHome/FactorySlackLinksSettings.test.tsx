// A linked channel shows its watcher's state, and what its last Repair couldn't carry.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as factoryApi from "@/lib/factoryApi";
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
  it("labels a starting watcher and shows why it is starting", async () => {
    renderSettings();
    expect(await screen.findByText("Starting")).toBeInTheDocument();
    expect(screen.getByText(/Starting the Slack manager/)).toBeInTheDocument();
  });

  it("lists what the last Repair couldn't carry, unknown and refused apart", async () => {
    renderSettings();
    expect(await screen.findByText(/Not a full recovery/)).toBeInTheDocument();
    expect(screen.getByText(/started from 2026-12-12T10:00:00Z/)).toBeInTheDocument();
    expect(screen.getByText(/a message may be forwarded twice/)).toBeInTheDocument();
    const unknown = screen.getByRole("list", { name: "Deliveries with an unknown outcome" });
    expect(
      within(unknown)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["Slack C0STARTING 1797000000.000100"]);
    const refused = screen.getByRole("list", { name: "Refused deliveries" });
    expect(
      within(refused)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["Slack C0STARTING 1797000100.000100"]);
  });
});
