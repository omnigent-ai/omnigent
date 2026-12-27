/** Standard mounted Sidebar with a fresh query cache for each test; `setOpen` rerenders it. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { BrowserRouter, MemoryRouter, Route, Routes } from "react-router-dom";
import { getBasePath } from "@/lib/basePath";
import { RoutingProvider, type RoutingApi } from "@/lib/routing";
import { vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { Sidebar } from "@/shell/Sidebar";
import { resetSidebarWidthStoreForTesting } from "@/hooks/useResizableSidebar";
import { writePanelSizePreference } from "@/lib/panelSizePreferences";

/** Set the real resize store before rendering or resizing a mounted sidebar. */
export function setSidebarWidth(width: number) {
  act(() => {
    writePanelSizePreference("sidebarWidthPx", width);
    resetSidebarWidthStoreForTesting();
  });
}

export function hoverIntoActionsPanel(link: HTMLElement) {
  fireEvent.pointerEnter(link, { pointerType: "mouse" });
  const panel = screen.getByTestId("session-actions-panel");
  fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: panel });
  fireEvent.pointerEnter(panel, { pointerType: "mouse", relatedTarget: link });
  return panel;
}

export function openActionsPanelMore(panel: HTMLElement) {
  // Leave the panel before any interaction inside it: jsdom's React leave
  // synthesis skips a panel pointerleave once a descendant handled a click.
  fireEvent.pointerLeave(panel, { pointerType: "mouse", relatedTarget: document.body });
  fireEvent.pointerDown(within(panel).getByTestId("conversation-actions"), {
    button: 0,
    pointerType: "mouse",
  });
  return screen.getByRole("menu");
}

/**
 * `info` is the server info served; else `features` serves the fallback info with
 * those flags; with neither, info stays loading.
 */
export function renderSidebar(
  props: {
    open?: boolean;
    onClose?: () => void;
    onOpen?: () => void;
    route?: string;
    browserHistory?: boolean;
    routing?: RoutingApi;
    /** Match `route` against this path, as the app's routes do, so the sidebar reads its params. */
    routePattern?: string;
    dragProgress?: number | null;
    features?: Record<string, boolean>;
    info?: ServerInfo;
    /** Rendered inside the router after the sidebar, e.g. a location probe. */
    children?: ReactNode;
    queryClient?: QueryClient;
  } = {},
) {
  const qc =
    props.queryClient ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const info =
    props.info ??
    (props.features ? { ...FALLBACK_SERVER_INFO, features: props.features } : "loading");
  const onClose = props.onClose ?? vi.fn();
  const Router = props.browserHistory ? BrowserRouter : MemoryRouter;
  const routerProps = props.browserHistory
    ? { basename: getBasePath() || undefined }
    : { initialEntries: [props.route ?? "/"] };
  const tree = (open: boolean) => (
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider info={info}>
        <SidebarDataProvider>
          <TooltipProvider>
            <Router {...routerProps}>
              {props.routePattern ? (
                <Routes>
                  <Route
                    path={props.routePattern}
                    element={
                      <Sidebar
                        open={open}
                        onClose={onClose}
                        onOpen={props.onOpen}
                        dragProgress={props.dragProgress}
                      />
                    }
                  />
                </Routes>
              ) : (
                <Sidebar
                  open={open}
                  onClose={onClose}
                  onOpen={props.onOpen}
                  dragProgress={props.dragProgress}
                />
              )}
              {props.children}
            </Router>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(tree(props.open ?? true), {
    wrapper: props.routing
      ? ({ children }) => <RoutingProvider value={props.routing!}>{children}</RoutingProvider>
      : undefined,
  });
  return { ...view, setOpen: (open: boolean) => view.rerender(tree(open)) };
}
