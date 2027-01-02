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
import {
  SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
  SCHEDULED_TASK_ORIGIN_LABEL_KEY,
} from "@/lib/automationSessions";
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
const run = {
  labels: {
    [SCHEDULED_TASK_ORIGIN_LABEL_KEY]: "task",
    [SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY]: "run",
  },
};
/** A long list that draws quickly: one automation's runs share a card. */
const runs = (count: number) =>
  Array.from({ length: count }, (_, index) => session(`s${index}`, 1_000 - index, run));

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
    brokenCursor,
  }: {
    /** Each waiting session's prompts, as its snapshot holds them. */
    prompts?: Record<string, Record<string, unknown>[]>;
    /** The viewer's Main session. */
    main?: string | null;
    /** The page after this session answers with this error. */
    brokenCursor?: { id: string; status: number; code?: string };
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
      if (after !== null && after === brokenCursor?.id) {
        const { status, code } = brokenCursor;
        return answer({ error: { code, message: "No such page" } }, status);
      }
      const start = after === null ? 0 : rows.findIndex((row) => row.id === after) + 1;
      const page = rows.slice(start, start + Number(searchParams.get("limit")));
      // As on the real server, a page also brings its sessions' families, past the cursor.
      const families = new Set(page.flatMap((row) => row.family?.id ?? []));
      const relatives = rows.filter((row) => row.family && families.has(row.family.id));
      return answer({
        ...sessionRowsPage(page, start + page.length < rows.length),
        data: [...new Set([...page, ...relatives])],
        page_boundary: page.at(-1) ?? null,
      });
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
    // Without the sidebar's own read of pinned sessions.
    pagesRead: () =>
      requests.filter((url) => url.includes("visibility=mine") && !url.includes("pinned")),
    /** Reads of single sessions: their prompts, replies and branches. */
    cardReads: () => requests.filter((url) => /^\/v1\/sessions\/(?!projects)/.test(url)),
  };
}

const cards = (lane: string) =>
  within(screen.getByTestId(`kanban-column-${lane}`)).queryAllByTestId("kanban-card");
const briefMe = async () => {
  await waitFor(() => expect(screen.getByRole("button", { name: "Brief me" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Brief me" }));
};
const loadMore = async () => {
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Load more sessions" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Load more sessions" }));
};
/** Long enough for another page read, if one were coming. */
const pause = () =>
  act(async () => {
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 60);
    });
  });

it("asks for 200 sessions in pages, not counting the families they bring", async () => {
  const family = { id: "f", representative_id: "s0", pinned: false };
  const relatives = Array.from({ length: 90 }, (_, index) => session(`old${index}`, 9, { family }));
  const [lead, ...rest] = runs(300);
  const { pagesRead } = renderOverview([{ ...lead, family }, ...rest, ...relatives]);

  await screen.findByText(/^300 sessions loaded/, undefined, { timeout: 4_000 });
  await pause();
  expect(pagesRead()).toHaveLength(7);
  await loadMore();
  expect(await screen.findByText(/^330 sessions loaded/)).toBeInTheDocument();
});

it("says so when a page can't be read, and leaves the next try to Load more", async () => {
  const { pagesRead } = renderOverview(runs(90), { brokenCursor: { id: "s59", status: 500 } });

  await screen.findByText("Some sessions couldn’t be loaded.");
  await pause();
  expect(pagesRead()).toHaveLength(3);
  expect(screen.getByTestId("kanban-card-runs")).toHaveTextContent("60 runs");
  await loadMore();
  await waitFor(() => expect(pagesRead()).toHaveLength(4));
  expect(await screen.findByText("Some sessions couldn’t be loaded.")).toBeInTheDocument();
});

it("gives up on a list whose cursor goes stale every time it starts over", async () => {
  const brokenCursor = { id: "s29", status: 400, code: "stale_cursor" };
  const { pagesRead } = renderOverview(runs(90), { brokenCursor });
  const staleReads = () => pagesRead().filter((url) => url.includes("after="));

  await waitFor(() => expect(staleReads()).toHaveLength(10), { timeout: 4_000 });
  await pause();
  expect(staleReads()).toHaveLength(10);
  expect(screen.getByText(/^30 sessions loaded/)).toBeInTheDocument();
});

it("leads with the longest wait and names each card's project and, once on screen, what it asks", async () => {
  const family = { id: "f", representative_id: "lead", pinned: false };
  const waiting = { status: "running", pending_elicitations_count: 1 } as const;
  const question = { question: "Which database?", options: [{ label: "Postgres" }] };
  const { cardReads } = renderOverview(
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

  await waitFor(() => expect(cards("Needs attention")).toHaveLength(3));
  expect(cardReads()).toEqual([]);
  scrollCardsIntoView();
  await waitFor(() => expect(screen.getAllByTestId("kanban-card-prompt")).toHaveLength(2));
  const [first, second, third] = cards("Needs attention");
  expect(within(first).getByTestId("kanban-card-prompt")).toHaveTextContent(/^Which database\?$/);
  expect(within(second).getByTestId("kanban-card-prompt")).toHaveTextContent(
    "1 of 2: Allow the push?",
  );
  expect(within(second).getByTestId("kanban-card-project")).toHaveTextContent("Payments");
  expect(within(third).getByText("failed")).toBeInTheDocument();
  expect(within(third).queryByTestId("kanban-card-project")).toBeNull();
});

it("reads a card's last reply only once the card is on screen, and one per automation", async () => {
  const { cardReads } = renderOverview([
    session("run 3", 300, run),
    session("run 2", 200, run),
    session("by hand", 100),
  ]);

  await waitFor(() => expect(cards("Done")).toHaveLength(2));
  expect(within(cards("Done")[0]).getByTestId("kanban-card-runs")).toHaveTextContent("2 runs");
  expect(cardReads()).toEqual([]);
  scrollCardsIntoView();
  expect(await screen.findByText("Reply of run%203.")).toBeInTheDocument();
  expect(cardReads()).toHaveLength(2);

  // A search finds each run, also one the shared card stood for.
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "run 2" } });
  expect(cards("Done")).toHaveLength(1);
  expect(within(cards("Done")[0]).getByText("run 2")).toBeInTheDocument();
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
  renderOverview([session("main", 1)], { main: "main" });
  // Until the Main session is known, a click would start a new session instead.
  expect(screen.getByRole("button", { name: "Brief me" })).toBeDisabled();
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

it("opens on what needs the viewer on a phone, and starts a new session for the brief", async () => {
  viewport.isMobile = true;
  renderOverview([session("main", 1)], { main: "main" });
  // Phones show one lane at a time; the only card is in Done.
  expect(await screen.findByRole("tab", { name: /Needs attention/ })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  // There's no room for the Main session beside the board.
  await briefMe();
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/\?prompt=/);
});

it("offers a retry when the sessions can't be read", async () => {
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
