// Renders Otto's UI with the providers the app supplies: queries, server capabilities
// with the `assistant` feature on, tooltips and a router.
import type { ReactElement, ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { type InitialEntry, MemoryRouter } from "react-router-dom";

import { TooltipProvider } from "@/components/ui/tooltip";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { useLocation } from "@/lib/routing";

export const OTTO_INFO: ServerInfo = {
  ...SERVER_INFO_OFFLINE_FALLBACK,
  features: { assistant: true },
};

function LocationProbe() {
  const location = useLocation();
  return <output aria-label="location">{location.pathname}</output>;
}

export function renderWithOtto(
  element: ReactElement,
  { info = OTTO_INFO, path = "/" }: { info?: ServerInfo | "loading"; path?: InitialEntry } = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 }, mutations: { retry: false } },
  });
  const wrap = (children: ReactNode) => (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={info}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            {children}
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  return { ...render(wrap(element)), queryClient };
}
