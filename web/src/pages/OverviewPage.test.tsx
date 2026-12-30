// The Overview over the app's real session list, with only the network faked: a stub of
// the list's paging would hide how it merges the pages it reads.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { SCHEDULED_TASK_ORIGIN_LABEL_KEY } from "@/lib/automationSessions";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { sessionRowsPage } from "@/lib/sidebarData";
import { wireListRow } from "@/test/sessionListWire";
import { OverviewPage } from "./OverviewPage";
import { OVERVIEW_BRIEF_REQUEST } from "./overviewBrief";

const viewport = vi.hoisted(() => ({ isMobile: false }));
vi.mock(import("@/hooks/useIsMobileViewport"), async (importOriginal) => ({
  ...(await importOriginal()),
  useIsMobileViewport: () => viewport.isMobile,
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));
vi.mock("@/projectHome/ProjectSessionPanel", () => ({
  // Like the real composer, it takes the session's draft only as it mounts.
  ProjectSessionPanel: ({ sessionId }: { sessionId: string }) => {
    const [draft] = useState(() => getSessionDraft(sessionId)?.text);
    return <output data-testid="quick-view">{draft}</output>;
  },
}));

/** Reports every observed card as on screen when called. */
let scrollCardsIntoView: () => void;

beforeEach(() => {
  viewport.isMobile = false;
  const callbacks = new Set<() => void>();
  scrollCardsIntoView = () => act(() => callbacks.forEach((callback) => callback()));
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      private readonly report: () => void;
      constructor(callback: IntersectionObserverCallback) {
        this.report = () =>
          callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          );
      }
      observe() {
        callbacks.add(this.report);
      }
      disconnect() {
        callbacks.delete(this.report);
      }
    },
  );
});
afterEach(() => {
  cleanup();
  clearSessionDrafts();
  localStorage.clear();
  vi.unstubAllGlobals();
});

const session = (id: string, updated_at: number, extra: Partial<Conversation> = {}) =>
  wireListRow(id, { title: id, owner: "alice", permission_level: 4, updated_at, ...extra });
const many = (count: number) =>
  Array.from({ length: count }, (_, index) => session(`s${index}`, 1_000 - index));

function Location() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{pathname + search}</output>;
}

/** Render the page against a server holding *rows*; returns the requests it got. */
function renderOverview(
  rows: Conversation[],
  {
    prompts = {},
    main = null,
    failAfter,
  }: {
    /** Each waiting session's prompts, as its snapshot holds them. */
    prompts?: Record<string, Record<string, unknown>[]>;
    /** The viewer's Main session. */
    main?: string | null;
    /** The page after this session can't be read. */
    failAfter?: string;
  } = {},
) {
  const requests: string[] = [];
  const answer = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  vi.stubGlobal("fetch", async (input: string) => {
    const { pathname, search, searchParams } = new URL(input, "http://localhost");
    requests.push(pathname + search);
    if (pathname === "/v1/sessions") {
      if (searchParams.get("visibility") !== "mine" || searchParams.get("pinned")) {
        return answer(sessionRowsPage([]));
      }
      const after = searchParams.get("after");
      if (after !== null && after === failAfter) return answer({}, 500);
      const start = after === null ? 0 : rows.findIndex((row) => row.id === after) + 1;
      const page = rows.slice(start, start + Number(searchParams.get("limit")));
      return answer(sessionRowsPage(page, start + page.length < rows.length));
    }
    if (pathname === "/v1/main-session") return answer({ session_id: main });
    const [, id, items] = /^\/v1\/sessions\/([^/]+)(\/items)?$/.exec(pathname) ?? [];
    if (items) {
      const content = [{ type: "output_text", text: `Reply of ${id}.` }];
      return answer({ data: [{ type: "message", role: "assistant", content }] });
    }
    if (id) {
      const row = rows.find((candidate) => candidate.id === id);
      return answer({ ...row, items: [], pending_elicitations: prompts[id] ?? [] });
    }
    return answer({ data: [] });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["projects"], [{ id: "p1", name: "Payments" }]);
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { main_session: main !== null } }}
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={["/overview"]}>
            <SidebarDataProvider>
              <Routes>
                <Route path="/overview" element={<OverviewPage />} />
                <Route path="/" element={null} />
              </Routes>
            </SidebarDataProvider>
            <Location />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return {
    mainLoaded: () => waitFor(() => expect(client.isFetching()).toBe(0)),
    // Without the sidebar's own read of pinned sessions.
    pagesRead: () =>
      requests.filter((url) => url.includes("visibility=mine") && !url.includes("pinned")),
    repliesRead: () => requests.filter((url) => url.includes("/items")),
  };
}

const cards = (lane: string) =>
  within(screen.getByTestId(`kanban-column-${lane}`)).queryAllByTestId("kanban-card");
const briefMe = async () =>
  fireEvent.click(await screen.findByRole("button", { name: "Brief me" }));

it("loads 200 sessions in pages, then leaves the rest to Load more", async () => {
  const { pagesRead } = renderOverview(many(300));

  expect(await screen.findByText("Showing your 210 most recent sessions")).toBeInTheDocument();
  expect(pagesRead()).toHaveLength(7);
  fireEvent.click(screen.getByRole("button", { name: "Load more sessions" }));
  expect(await screen.findByText("Showing your 240 most recent sessions")).toBeInTheDocument();
});

it("stops after a page it can't read and keeps what it has", async () => {
  const { pagesRead } = renderOverview(many(300), { failAfter: "s59" });

  await waitFor(() => expect(pagesRead()).toHaveLength(3));
  // Long enough for another read, if one were coming.
  await act(async () => {
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 50);
    });
  });
  expect(pagesRead()).toHaveLength(3);
  expect(screen.getByText("Showing your 60 most recent sessions")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Load more sessions" })).toBeEnabled();
});

it("leads with the longest wait, says what it asks, and names each card's project", async () => {
  const family = { id: "f", representative_id: "lead", pinned: false };
  const waiting = { status: "running", pending_elicitations_count: 1 } as const;
  const question = { question: "Which database?", options: [{ label: "Postgres" }] };
  renderOverview(
    [
      session("failed", 900, { status: "failed" }),
      session("late", 800, { ...waiting, pending_elicitations_count: 2, project_id: "p1" }),
      session("lead", 700, { family }),
      // The wait is on a nested session; its card must still lead and say what it asks.
      session("nested", 300, { ...waiting, family }),
    ],
    {
      prompts: {
        late: [
          { elicitation_id: "e1", params: { mode: "form", message: "Allow the **push**?" } },
          { elicitation_id: "e2", params: { mode: "form", message: "Second" } },
        ],
        nested: [
          {
            elicitation_id: "e3",
            params: { mode: "form", message: "Asks", ask_user_question: { questions: [question] } },
          },
        ],
      },
    },
  );

  await waitFor(() => expect(screen.getAllByTestId("kanban-card-prompt")).toHaveLength(2));
  const [first, second, third] = cards("Needs attention");
  expect(within(first).getByTestId("kanban-card-prompt")).toHaveTextContent("Which database?");
  expect(within(second).getByTestId("kanban-card-prompt")).toHaveTextContent(
    "Allow the push? +1 more",
  );
  expect(within(second).getByTestId("kanban-card-project")).toHaveTextContent("Payments");
  expect(within(third).getByText("failed")).toBeInTheDocument();
  expect(within(third).queryByTestId("kanban-card-project")).toBeNull();
});

it("reads a card's last reply only once the card is on screen, and one per automation", async () => {
  const run = { labels: { [SCHEDULED_TASK_ORIGIN_LABEL_KEY]: "task" } };
  const { repliesRead } = renderOverview([
    session("run 3", 300, run),
    session("run 2", 200, run),
    session("by hand", 100),
  ]);

  await waitFor(() => expect(cards("Done")).toHaveLength(2));
  expect(within(cards("Done")[0]).getByTestId("kanban-card-runs")).toHaveTextContent("2 runs");
  expect(repliesRead()).toEqual([]);
  scrollCardsIntoView();
  expect(await screen.findByText("Reply of run%203.")).toBeInTheDocument();
  expect(repliesRead()).toHaveLength(2);
});

it("prefills a new session with the request for a brief", async () => {
  renderOverview([session("a", 1)]);
  await briefMe();

  const { pathname, searchParams } = new URL(
    screen.getByTestId("location").textContent!,
    "http://localhost",
  );
  expect(pathname).toBe("/");
  expect(searchParams.get("prompt")).toBe(OVERVIEW_BRIEF_REQUEST);
});

it("asks the Main session beside the board, also when it's already open", async () => {
  const { mainLoaded } = renderOverview([session("main", 1)], { main: "main" });
  await screen.findByTestId("kanban-card");
  await mainLoaded();
  await briefMe();
  expect(screen.getByTestId("quick-view").textContent).toBe(OVERVIEW_BRIEF_REQUEST);
  expect(screen.getByTestId("location")).toHaveTextContent("/overview?session=main");

  // A message the viewer was writing there is kept; an empty composer takes the request.
  setSessionDraft("main", { text: "Half-written", files: [] });
  await briefMe();
  expect(screen.getByTestId("quick-view").textContent).toBe("Half-written");
  clearSessionDrafts();
  await briefMe();
  expect(screen.getByTestId("quick-view").textContent).toBe(OVERVIEW_BRIEF_REQUEST);
});

it("starts a new session for the brief on a phone, which has no room beside the board", async () => {
  viewport.isMobile = true;
  const { mainLoaded } = renderOverview([session("main", 1)], { main: "main" });
  await screen.findByTestId("kanban-card");
  await mainLoaded();
  await briefMe();

  expect(screen.getByTestId("location")).toHaveTextContent(/^\/\?prompt=/);
});

it("says so when there are no sessions, and offers a retry when they can't be read", async () => {
  renderOverview([]);
  expect(await screen.findByText(/You have no sessions yet/)).toBeInTheDocument();
  cleanup();

  vi.stubGlobal("fetch", async () => new Response("{}", { status: 403 }));
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <MemoryRouter>
          <SidebarDataProvider>
            <OverviewPage />
          </SidebarDataProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("button", { name: "Try again" })).toBeEnabled();
});
