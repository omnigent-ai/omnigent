// Guard both warning surfaces when the list replica has no disk report but the host does.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { Host, HostDiskStatus } from "@/hooks/useHosts";
import { HostBadge } from "./HostBadge";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SettingsHarnessesSection } from "@/pages/settings/SettingsHarnessesSection";

const host = {
  host_id: "disk-host",
  name: "Example machine",
  owner: "local",
  status: "online",
  configured_harnesses: { "claude-native": true },
  disk_status: null,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function diskReport(level: HostDiskStatus["level"]): HostDiskStatus {
  return {
    level,
    // The server clock is a day ahead of the browser.
    checked_at: Date.now() / 1000 + 86_400,
    volumes: [
      {
        path: "/work",
        free_bytes: { critical: 1, low: 5, normal: 30 }[level] * 1024 ** 3,
        total_bytes: 100 * 1024 ** 3,
        level,
      },
    ],
  };
}

function mountWarnings(listWarns = false) {
  const state = {
    critical: true,
    listedHost: { ...host, disk_status: listWarns ? diskReport("critical") : null } as Host,
    list: "ok" as "ok" | "failed" | "pending",
    detail: "ok" as "ok" | "failed" | "pending",
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(
      input instanceof Request ? input.url : String(input),
      window.location.origin,
    );
    let body: unknown = { data: [], has_more: false };
    if (url.pathname === "/v1/hosts") {
      if (state.list === "failed") return new Response("Unavailable", { status: 503 });
      if (state.list === "pending") return new Promise<Response>(() => {});
      body = { hosts: [state.listedHost] };
    }
    if (url.pathname === "/v1/hosts/disk-host") {
      if (state.detail === "failed") return new Response("Unavailable", { status: 503 });
      if (state.detail === "pending") return new Promise<Response>(() => {});
      body = {
        ...host,
        disk_status: diskReport(state.critical ? "critical" : "normal"),
      };
    }
    if (url.pathname === "/v1/sessions/disk-session")
      body = {
        id: "disk-session",
        object: "conversation",
        created_at: 1,
        updated_at: 1,
        host_id: "disk-host",
        labels: {},
        permission_level: "owner",
        workspace: "/work",
      };
    return new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/settings/harnesses"]}>
            <section aria-label="Host badge">
              <HostBadge sessionId="disk-session" appearance="header" />
            </section>
            <section aria-label="Machine settings">
              <SettingsHarnessesSection />
            </section>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { client, state };
}

function openBadgeMenu() {
  fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
  return within(screen.getByTestId("composer-host-menu"));
}

it("reads host-routed detail for the badge and selected Machine warning", async () => {
  // This cross-replica journey catches a missing warning that single-replica fixtures hide.
  const { client, state } = mountWarnings();
  const settings = within(screen.getByRole("region", { name: "Machine settings" }));
  await waitFor(() => expect(settings.getByText("Disk almost full")).toBeInTheDocument());
  const badge = openBadgeMenu();
  expect(badge.getByText("Disk almost full")).toBeInTheDocument();
  expect(settings.getByText(/1.0 GiB free of/)).toBeInTheDocument();
  state.critical = false;
  await act(() => client.invalidateQueries({ queryKey: ["hosts"] }));
  await waitFor(() => expect(badge.queryByText(/Disk almost full/)).toBeNull());
  expect(settings.queryByText("Disk almost full")).toBeNull();
  client.clear();
});

it.each([
  { failure: "failed", failList: false },
  { failure: "pending", failList: false },
  { failure: "failed", failList: true },
  { failure: "pending", failList: true },
] as const)(
  "expires cached warnings with $failure refreshes (list also unavailable: $failList)",
  async ({ failure, failList }) => {
    // A real query-cache journey guards the escaped stale-data bug across both consumers.
    vi.useFakeTimers();
    const { client, state } = mountWarnings(failList);
    await act(() => vi.advanceTimersByTimeAsync(100));
    await act(() => vi.advanceTimersByTimeAsync(100));
    const settings = within(screen.getByRole("region", { name: "Machine settings" }));
    const badge = openBadgeMenu();
    expect(badge.getByText("Disk almost full")).toBeInTheDocument();
    expect(settings.getByText("Disk almost full")).toBeInTheDocument();

    state.detail = failure;
    state.list = failList ? failure : "ok";
    // Neither a stale detail nor a stale list may keep the warning alive.
    await act(async () => {
      void client.invalidateQueries({ queryKey: ["hosts"] });
      await vi.advanceTimersByTimeAsync(600_001);
    });
    expect(badge.queryByText("Disk almost full")).toBeNull();
    expect(settings.queryByText("Disk almost full")).toBeNull();

    // A current low warning from the list remains available during the detail failure.
    await client.cancelQueries({ queryKey: ["hosts", { includeSandbox: true }] });
    state.list = "ok";
    state.listedHost.disk_status = diskReport("low");
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["hosts", { includeSandbox: true }] });
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(badge.getByText("Disk space is low")).toBeInTheDocument();
    expect(settings.getByText("Disk space is low")).toBeInTheDocument();

    await client.cancelQueries({ queryKey: ["hosts"] });
    state.detail = "ok";
    state.listedHost.disk_status = null;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["hosts"] });
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(badge.getByText("Disk almost full")).toBeInTheDocument();
    // Losing advertised support must also hide a previously successful cached detail.
    delete state.listedHost.disk_status;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["hosts", { includeSandbox: true }] });
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(badge.queryByText("Disk almost full")).toBeNull();
    expect(settings.queryByText("Disk almost full")).toBeNull();
    client.clear();
  },
);
