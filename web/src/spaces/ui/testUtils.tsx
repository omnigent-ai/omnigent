// Test helpers for the space UI: a space fixture and a render with the providers the app
// supplies (queries, server capabilities with spaces on, tooltips, a router).
import type { ReactElement, ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { type InitialEntry, MemoryRouter, Route, Routes } from "react-router-dom";

import { TooltipProvider } from "@/components/ui/tooltip";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { useLocation } from "@/lib/routing";
import type { Space } from "@/spaces/api/spaceApi";

export function spaceFixture(overrides: Partial<Space> = {}): Space {
  return {
    id: "space-1",
    name: "Launch board",
    owner_id: "owner@example.com",
    viewer_id: "owner@example.com",
    published_revision: "rev-1",
    version: "1",
    permissions: { read: true, write_data: true, publish: true, manage: true },
    ...overrides,
  };
}

export const SPACES_INFO: ServerInfo = {
  ...SERVER_INFO_OFFLINE_FALLBACK,
  features: { spaces: true },
  // A server whose store keeps space grants; tests of one without them override it.
  space_sharing: true,
  space_copy: true,
  space_templates: true,
  space_template_links: true,
  // The local store keeps a deleted space for an undo; tests of a store that deletes outright
  // override it.
  space_restore: true,
  space_drafts: true,
};

/** Shows the router's current location, for asserting where a click navigated. */
export function LocationProbe() {
  const location = useLocation();
  return (
    <output aria-label="location" data-state={JSON.stringify(location.state ?? null)}>
      {`${location.pathname}${location.search}`}
    </output>
  );
}

export function renderWithSpaces(
  element: ReactElement,
  {
    info = SPACES_INFO,
    path = "/",
    route,
    queryClient = new QueryClient({
      // Queries that retry on their own do it at once here.
      defaultOptions: { queries: { retry: false, retryDelay: 0 }, mutations: { retry: false } },
    }),
  }: {
    info?: ServerInfo | "loading";
    path?: InitialEntry;
    /** A route pattern for `element`, so it can read its params. */
    route?: string;
    queryClient?: QueryClient;
  } = {},
) {
  const wrap = (children: ReactNode) => (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={info}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            {route ? (
              <Routes>
                <Route path={route} element={children} />
                <Route path="*" element={null} />
              </Routes>
            ) : (
              children
            )}
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const result = render(wrap(element));
  return { ...result, queryClient, rerender: (next: ReactElement) => result.rerender(wrap(next)) };
}
