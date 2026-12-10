// Short ticket links use the real app router and authorized HTTP APIs without leaking lookup failures.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigationType } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import App from "./App";

const PROJECT = "a".repeat(32);
const TICKET = "b".repeat(32);
const clients: QueryClient[] = [];

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
});

function LocationProbe() {
  const { pathname, search } = useLocation();
  const navigation = useNavigationType();
  return (
    <output data-testid="location" data-navigation={navigation}>
      {pathname}
      {search}
    </output>
  );
}

function openLink({
  ref = "T-7",
  factory = true,
  factoryAvailable = true,
  status = 200,
  projectStatus = 200,
  prefix = "",
  projectId = PROJECT,
}: {
  ref?: string;
  factory?: boolean;
  factoryAvailable?: boolean;
  status?: number;
  projectStatus?: number;
  prefix?: string;
  projectId?: string;
} = {}) {
  const projectRequests: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path.startsWith("/v1/projects/")) projectRequests.push(path);
    if (path === `/v1/projects/${projectId}/tickets/numbers/T-7`)
      return Response.json(status === 200 ? { id: TICKET, project_id: PROJECT, number: 7 } : {}, {
        status,
      });
    if (path === `/v1/projects/${projectId}`)
      return Response.json(projectStatus === 200 ? { id: PROJECT, name: "Current name" } : {}, {
        status: projectStatus,
      });
    return Response.json({}, { status: 404 });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { factory },
          factory_available: factoryAvailable,
        }}
      >
        <RoutingProvider value={basenamedRouting(prefix)}>
          <MemoryRouter initialEntries={[`${prefix}/projects/${projectId}/${ref}`]}>
            <SidebarDataProvider identityReady={false}>
              <TooltipProvider>
                <Routes>
                  <Route
                    path={`${prefix}/projects/:projectName`}
                    element={<p>Ticket destination</p>}
                  />
                  <Route path="*" element={<App basename={prefix} />} />
                </Routes>
                <LocationProbe />
              </TooltipProvider>
            </SidebarDataProvider>
          </MemoryRouter>
        </RoutingProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { projectRequests, client };
}

it.each(["", "/mount"])(
  "replaces a short link with the current project ticket URL under '%s'",
  async (prefix) => {
    const { projectRequests } = openLink({ prefix });
    expect(await screen.findByText("Ticket destination")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      `${prefix}/projects/Current%20name?projectId=${PROJECT}&ticket=${TICKET}`,
    );
    expect(screen.getByTestId("location")).toHaveAttribute("data-navigation", "REPLACE");
    expect(projectRequests).toEqual([
      `/v1/projects/${PROJECT}/tickets/numbers/T-7`,
      `/v1/projects/${PROJECT}`,
    ]);
  },
);

it.each([
  { status: 404 },
  { status: 403 },
  { projectStatus: 403 },
  { projectId: "not-an-id", status: 400 },
  { ref: "not-a-ticket" },
])("uses the same not-found page for %j", async (options) => {
  const { projectRequests, client } = openLink(options);
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeInTheDocument();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByText("Ticket destination")).not.toBeInTheDocument();
  if (options.ref) expect(projectRequests).toHaveLength(0);
  else expect(projectRequests).toHaveLength(options.projectStatus ? 2 : 1);
});

// Guards shared-project recipients whose personal flag is off, an easy scope mismatch to miss.
it.each([
  { factory: true, factoryAvailable: true },
  { factory: false, factoryAvailable: true },
  { factory: true, factoryAvailable: false },
  { factory: false, factoryAvailable: false },
])("gates short-link resolution by server availability for %j", async (options) => {
  const { projectRequests, client } = openLink(options);
  if (options.factoryAvailable) {
    expect(await screen.findByText("Ticket destination")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/projects/Current%20name?projectId=${PROJECT}&ticket=${TICKET}`,
    );
    expect(projectRequests).toEqual([
      `/v1/projects/${PROJECT}/tickets/numbers/T-7`,
      `/v1/projects/${PROJECT}`,
    ]);
  } else {
    expect(await screen.findByRole("heading", { name: "Page not found" })).toBeInTheDocument();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByText("Ticket destination")).not.toBeInTheDocument();
    expect(projectRequests).toEqual([]);
  }
});
