// Load more under Sessions must list another session even when the next pages hold only
// sessions filed in project folders. Drives the real Sidebar and its data hooks against
// a paged fetch stub.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MAX_PAGES_PER_LOAD_MORE } from "@/components/InfiniteScrollSentinel";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import { writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { Sidebar } from "./Sidebar";

const VIEWER = "member@example.test";
const AUTOMATION = { id: "proj_automation", name: "Omnigent Automation" };
const PAGE = sidebarConfig.sessionPageSize;

/** Newest first: each title is an unfiled session, followed by `runs` filed automation runs. */
function history(...blocks: [title: string, runs: number][]) {
  const rows = blocks.flatMap(([title, runs]) => [
    { title, projectId: null as string | null },
    ...Array.from({ length: runs }, () => ({ title: "", projectId: AUTOMATION.id })),
  ]);
  return rows.map(({ title, projectId }, index) => ({
    id: `conv_${index}`,
    object: "conversation",
    title: title || `Automation run ${index}`,
    created_at: rows.length - index,
    updated_at: rows.length - index,
    labels: {},
    owner: VIEWER,
    permission_level: LEVEL_OWNER,
    status: "idle",
    project_id: projectId,
  }));
}

let sessions: ReturnType<typeof history> = [];
/** The `after` cursor of each next page the viewer's own list requested. */
let nextPages: string[] = [];

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const href = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  const url = new URL(href, "http://localhost");
  const empty = { object: "list", data: [], first_id: null, last_id: null, has_more: false };
  if (url.pathname === "/v1/me") return json({ user_id: VIEWER });
  if (url.pathname === "/v1/sessions/projects") return json([AUTOMATION]);
  if (url.pathname === "/v1/projects/order")
    return json({ sort_mode: "name", ordered_project_ids: [] });
  if (
    url.pathname !== "/v1/sessions" ||
    url.searchParams.get("visibility") !== "mine" ||
    url.searchParams.get("pinned") === "true" ||
    url.searchParams.has("project")
  ) {
    return json(empty);
  }
  const after = url.searchParams.get("after");
  if (after !== null) nextPages.push(after);
  // A network round trip, so the list shows each page loading before it lands.
  await new Promise((resolve) => {
    setTimeout(resolve, 5);
  });
  const start = after === null ? 0 : sessions.findIndex((row) => row.id === after) + 1;
  const data = sessions.slice(start, start + Number(url.searchParams.get("limit")));
  return json({
    object: "list",
    data,
    first_id: data[0]?.id ?? null,
    last_id: data.at(-1)?.id ?? null,
    has_more: start + data.length < sessions.length,
  });
});

async function renderSidebar() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Sidebar open onClose={vi.fn()} />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: /^Omnigent Automation/ });
  await screen.findByText(sessions[0].title);
}

function loadMore() {
  return within(screen.getByTestId("sidebar-conversation-list")).getByRole("button", {
    name: /Load more|Loading/,
  });
}

/** The cursor that requests the page after the first `pages` pages. */
function cursorAfter(pages: number) {
  return sessions[pages * PAGE - 1].id;
}

beforeEach(() => {
  localStorage.clear();
  nextPages = [];
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe.each(["mine", "all"] as const)("Load more on the %s list", (owner) => {
  beforeEach(() => writeSidebarOwnerFilter(owner));

  it("keeps loading pages of folder sessions until it lists another session", async () => {
    // Page 1 holds one unfiled session, page 2 only automation runs, page 3 the next one.
    sessions = history(["Release checklist", 2 * PAGE - 1], ["Flaky test triage", 2 * PAGE]);
    await renderSidebar();
    expect(screen.queryByText("Flaky test triage")).toBeNull();

    fireEvent.click(loadMore());

    expect(await screen.findByText("Flaky test triage")).toBeVisible();
    await waitFor(() => expect(loadMore()).toHaveTextContent("Load more"));
    expect(loadMore()).toBeEnabled();
    // It stops at the page that listed the session; the next click asks for the rest.
    expect(nextPages).toEqual([cursorAfter(1), cursorAfter(2)]);
  });

  it(`stops after ${MAX_PAGES_PER_LOAD_MORE} pages that list nothing new`, async () => {
    sessions = history(
      ["Release checklist", (MAX_PAGES_PER_LOAD_MORE + 1) * PAGE - 1],
      ["Flaky test triage", PAGE],
    );
    await renderSidebar();

    fireEvent.click(loadMore());

    await waitFor(() => expect(nextPages).toHaveLength(MAX_PAGES_PER_LOAD_MORE));
    await waitFor(() => expect(loadMore()).toHaveTextContent("Load more"));
    expect(nextPages).toHaveLength(MAX_PAGES_PER_LOAD_MORE);
    expect(screen.queryByText("Flaky test triage")).toBeNull();

    fireEvent.click(loadMore());

    expect(await screen.findByText("Flaky test triage")).toBeVisible();
    expect(nextPages).toEqual(
      Array.from({ length: MAX_PAGES_PER_LOAD_MORE + 1 }, (_, page) => cursorAfter(page + 1)),
    );
  });
});
