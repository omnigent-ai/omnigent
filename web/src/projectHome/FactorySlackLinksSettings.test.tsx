// A linked channel whose watcher is starting shows a "Starting" badge and its reason.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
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
      },
    ],
    next_cursor: null,
  })),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("FactorySlackLinksSettings", () => {
  it("labels a starting watcher and shows why it is starting", async () => {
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
    expect(await screen.findByText("Starting")).toBeInTheDocument();
    expect(screen.getByText(/Starting the Slack manager/)).toBeInTheDocument();
  });
});
