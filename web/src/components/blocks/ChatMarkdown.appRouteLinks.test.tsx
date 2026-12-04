// An agent's explicit link to one of the app's pages, like `[T-1054](/tickets/T-1054)`,
// was read as a workspace file and failed to open. It routes in the app instead,
// leaving modified clicks (a new tab) to the browser.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

const PROJECT = "0123456789abcdef0123456789abcdef";

afterEach(cleanup);

const FILE_VIEWER = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: undefined,
  workspaceRoot: "/home/u/ws",
  workspaceHome: "/home/u",
};

function LocationProbe() {
  const location = useLocation();
  return <span data-testid="location">{location.pathname + location.search}</span>;
}

function renderLink(href: string): HTMLElement {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <FileViewerContext.Provider value={FILE_VIEWER}>
        <MemoryRouter initialEntries={["/c/lead"]}>
          <FilePathAwareMessageResponse>{`[the link](${href})`}</FilePathAwareMessageResponse>
          <LocationProbe />
        </MemoryRouter>
      </FileViewerContext.Provider>
    </QueryClientProvider>,
  );
  return screen.getByText("the link");
}

function click(link: HTMLElement, init: MouseEventInit = {}): MouseEvent {
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
  link.dispatchEvent(event);
  return event;
}

it.each([
  ["/tickets/T-1054", "/tickets/T-1054"],
  [`/projects/${PROJECT}?ticket=${PROJECT}`, `/projects/${PROJECT}?ticket=${PROJECT}`],
  [`/projects/${PROJECT}/orchestrator`, `/projects/${PROJECT}/orchestrator`],
  ["/c/worker_1", "/c/worker_1"],
])("opens %s in the app", async (href, route) => {
  const link = renderLink(href);
  expect(link.closest("a")).toHaveAttribute("href", route);
  expect(click(link).defaultPrevented).toBe(true);
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent(route));
});

it("leaves a cmd-click on a ticket link to the browser, for a new tab", () => {
  const link = renderLink("/tickets/T-1054");
  expect(click(link, { metaKey: true }).defaultPrevented).toBe(false);
  expect(screen.getByTestId("location")).toHaveTextContent("/c/lead");
});
