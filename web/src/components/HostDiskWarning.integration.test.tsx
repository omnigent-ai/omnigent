// Guard both warning surfaces when the list replica has no disk report but the host does.
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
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
});

it("reads host-routed detail for the badge and selected Machine warning", async () => {
  // This cross-replica journey catches a missing warning that single-replica fixtures hide.
  let critical = true;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(
      input instanceof Request ? input.url : String(input),
      window.location.origin,
    );
    let body: unknown = { data: [], has_more: false };
    if (url.pathname === "/v1/hosts") body = { hosts: [host] };
    if (url.pathname === "/v1/hosts/disk-host")
      body = {
        ...host,
        disk_status: {
          level: critical ? "critical" : "normal",
          checked_at: Date.now() / 1000,
          volumes: [
            {
              path: "/work",
              free_bytes: (critical ? 1 : 30) * 1024 ** 3,
              total_bytes: 100 * 1024 ** 3,
              level: critical ? "critical" : "normal",
            },
          ],
        },
      };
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
              <HostBadge sessionId="disk-session" />
            </section>
            <section aria-label="Machine settings">
              <SettingsHarnessesSection />
            </section>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  const badge = within(screen.getByRole("region", { name: "Host badge" }));
  const settings = within(screen.getByRole("region", { name: "Machine settings" }));
  await waitFor(() => expect(badge.getByText(/Disk almost full/)).toBeInTheDocument());
  expect(settings.getByText("Disk almost full")).toBeInTheDocument();
  expect(settings.getByText(/1.0 GiB free of/)).toBeInTheDocument();
  critical = false;
  await act(() => client.invalidateQueries({ queryKey: ["hosts"] }));
  await waitFor(() => expect(badge.queryByText(/Disk almost full/)).toBeNull());
  expect(settings.queryByText("Disk almost full")).toBeNull();
  client.clear();
});
