// Guard both warning surfaces when the list replica has no disk report but the host does.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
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

function mountWarnings() {
  const state = {
    critical: true,
    listedHost: { ...host } as Host,
    detail: "ok" as "ok" | "failed" | "pending",
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(
      input instanceof Request ? input.url : String(input),
      window.location.origin,
    );
    let body: unknown = { data: [], has_more: false };
    if (url.pathname === "/v1/hosts") body = { hosts: [state.listedHost] };
    if (url.pathname === "/v1/hosts/disk-host") {
      if (state.detail === "failed") return new Response("Unavailable", { status: 503 });
      if (state.detail === "pending") return new Promise<Response>(() => {});
      body = {
        ...host,
        disk_status: {
          level: state.critical ? "critical" : "normal",
          // The server clock is a day ahead of the browser.
          checked_at: Date.now() / 1000 + 86_400,
          volumes: [
            {
              path: "/work",
              free_bytes: (state.critical ? 1 : 30) * 1024 ** 3,
              total_bytes: 100 * 1024 ** 3,
              level: state.critical ? "critical" : "normal",
            },
          ],
        },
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

it.each(["failed", "pending"] as const)(
  "expires cached warnings while the list stays healthy and detail refreshes are %s",
  async (failure) => {
    // A real query-cache journey guards the escaped stale-data bug across both consumers.
    vi.useFakeTimers();
    const { client, state } = mountWarnings();
    await act(() => vi.advanceTimersByTimeAsync(100));
    await act(() => vi.advanceTimersByTimeAsync(100));
    const settings = within(screen.getByRole("region", { name: "Machine settings" }));
    const badge = openBadgeMenu();
    expect(badge.getByText("Disk almost full")).toBeInTheDocument();
    expect(settings.getByText("Disk almost full")).toBeInTheDocument();

    state.detail = failure;
    // Another replica still has no report; successful list polling must not retain the detail.
    await act(async () => {
      void client.invalidateQueries({ queryKey: ["hosts"] });
      await vi.advanceTimersByTimeAsync(600_001);
    });
    expect(badge.queryByText("Disk almost full")).toBeNull();
    expect(settings.queryByText("Disk almost full")).toBeNull();

    // A current low warning from the list remains available during the detail failure.
    state.listedHost.disk_status = { level: "low", checked_at: 1, volumes: [] };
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
