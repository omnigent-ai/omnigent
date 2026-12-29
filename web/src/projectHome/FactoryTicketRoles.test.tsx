// Guards card polling policies, authoritative readability, and late-frame isolation.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { fetchConversationsPage, useSetConversationMuted } from "@/hooks/useConversations";
import { clearSessionMuteState, MUTED_LABEL_KEY } from "@/lib/sessionMute";
import { TooltipProvider } from "@/components/ui/tooltip";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import {
  clearRecentlyCreated,
  recentlyCreatedSessions,
  type ConversationsInfiniteData,
} from "@/lib/sessionListCache";
import { FactoryTicketRoles, useSessionReadable } from "./FactoryTicketRoles";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { getCachedServerInfo, resolveServerInfo } from "@/lib/capabilities";
import { rememberOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { conversation } from "@/test/sidebarMockHelpers";
import { factoryKeys, type ProjectIdentity } from "@/lib/factoryApi";
import { TERMINAL_PROMPT_BLOCKED_ON } from "@/lib/events";

async function pollingPolicy(enabled: boolean) {
  const info = await resolveServerInfo();
  info.features = { ...info.features, reduced_ui_polling: enabled };
}

// Only the browser transport is replaced; the socket, cache and components run together.
class CardSocket {
  static OPEN = 1;
  static instances: CardSocket[] = [];
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  sent: { session_ids: string[] }[] = [];
  constructor() {
    CardSocket.instances.push(this);
  }
  send(message: string) {
    this.sent.push(JSON.parse(message));
  }
  open() {
    this.readyState = CardSocket.OPEN;
    this.onopen?.();
  }
  close() {
    this.readyState = 3;
    this.onclose?.(new CloseEvent("close", { code: 1000, wasClean: true }));
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

function Readable({ sessionId = "card-session" }: { sessionId?: string | null }) {
  return <output aria-label="Session readable">{String(useSessionReadable(sessionId))}</output>;
}

afterEach(() => {
  cleanup();
  sessionUpdatesSocket.stop();
  clearRecentlyCreated();
  clearSessionMuteState();
  CardSocket.instances = [];
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function renderRoleRows(
  responseReason?:
    | "question"
    | "others-question"
    | "approval"
    | "terminal"
    | "terminal-question"
    | "approval-question",
  harness: string | null = null,
) {
  const terminalWait = responseReason === "terminal" || responseReason === "terminal-question";
  const title = "Helper session with a very long title describing its implementation work";
  const description =
    "Coordinates implementation, reviews the complete change, and answers detailed questions about the ticket";
  const reviewerName = "Reviewer with a very long role name describing the review responsibility";
  const lead: ProjectIdentity = {
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    instructions: "Coordinate work",
    session_overrides: {},
    active_session_id: "lead-session",
    created_by_session_id: null,
    router: true,
    retired: null,
  };
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    const body = url.pathname.endsWith("/identities")
      ? {
          data: [
            lead,
            {
              ...lead,
              id: "reviewer",
              name: reviewerName,
              is_lead: false,
              active_session_id: null,
            },
          ],
          next_cursor: null,
        }
      : url.pathname === "/v1/sessions/lead-session"
        ? conversation("lead-session")
        : url.pathname === "/v1/sessions/helper-session"
          ? {
              ...conversation("helper-session", {
                title,
                harness,
                status: terminalWait ? "running" : "idle",
                blocked_on: terminalWait ? TERMINAL_PROMPT_BLOCKED_ON : null,
              }),
              pending_elicitations:
                responseReason === "approval" || responseReason === "approval-question" ? [{}] : [],
            }
          : url.pathname.endsWith("/sessions")
            ? {
                data: [
                  { session_id: "lead-session", involvement: description },
                  { session_id: "helper-session", involvement: "Implements the fix" },
                ],
                next_cursor: null,
              }
            : {};
    return new Response(JSON.stringify(body));
  });
  await pollingPolicy(false);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Location() {
    return <output aria-label="Location">{useLocation().pathname}</output>;
  }
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider>
          <FactoryTicketRoles
            projectId="demo"
            ticketId="ticket"
            labels={[{ key: "assignee", value: reviewerName }]}
            ask={
              responseReason?.endsWith("question")
                ? {
                    reason: "question",
                    question: "Which approach?",
                    responders: [
                      responseReason === "others-question" ? "ann@example.com" : "you@example.com",
                    ],
                    raised_by_session_id: "helper-session",
                  }
                : null
            }
            viewerId="you@example.com"
          />
          <Location />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const helper = await screen.findByRole("link", { name: new RegExp(title) });
  await waitFor(() =>
    expect(screen.getAllByTestId("factory-role-status")[0]).toBeEmptyDOMElement(),
  );
  return { ...view, client, title, description, reviewerName, helper };
}

async function cardSocketJourney(
  initialReadFails: boolean,
  insertAfterUnmount?: "list" | "discovery",
  reducedPolling = true,
  livePolicy = false,
) {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", CardSocket);
  const requests: string[] = [];
  let failRead = initialReadFails;
  let status = "idle";
  const coldOff = !reducedPolling && getCachedServerInfo() === null;
  if (!reducedPolling) expect(coldOff).toBe(true);
  let serverPolicy = reducedPolling;
  let finishInfo!: (response: Response) => void;
  const row = () => ({
    id: "card-session",
    created_at: 1,
    status,
    permission_level: 100,
    labels: {},
    runner_online: true,
  });
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    requests.push(url.pathname);
    if (url.pathname === "/v1/info") {
      return coldOff
        ? new Promise<Response>((resolve) => {
            finishInfo = resolve;
          })
        : new Response(JSON.stringify({ features: { reduced_ui_polling: serverPolicy } }));
    }
    if (url.pathname === "/v1/sessions/card-session" && failRead) {
      return new Response("{}", { status: 503 });
    }
    if (url.pathname === "/v1/sessions") {
      return new Response(
        JSON.stringify({
          object: "list",
          data: [
            {
              ...row(),
              id: "sidebar-session",
              object: "conversation",
              title: "Recent session",
              created_at: 100,
              updated_at: 100,
            },
            { ...row(), object: "conversation", title: null, updated_at: 1 },
          ],
          first_id: "sidebar-session",
          last_id: "card-session",
          has_more: false,
        }),
      );
    }
    const body =
      url.pathname === "/v1/sessions/card-session"
        ? row()
        : url.pathname.endsWith("/identities")
          ? { data: [], next_cursor: null }
          : url.pathname.endsWith("/sessions")
            ? {
                data: [{ session_id: "card-session", involvement: "Implements the fix" }],
                next_cursor: null,
              }
            : {};
    return new Response(JSON.stringify(body));
  });
  const boot = resolveServerInfo();
  if (!coldOff) await pollingPolicy(reducedPolling);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const sidebarKey = ["conversations", "", false];
  client.setQueryData<ConversationsInfiniteData>(sidebarKey, {
    pages: [
      {
        data: [
          {
            ...row(),
            id: "sidebar-session",
            object: "conversation",
            title: "Recent session",
            status: "idle",
            created_at: 100,
            updated_at: 100,
          },
          ...(initialReadFails
            ? [
                {
                  ...row(),
                  object: "conversation" as const,
                  title: null,
                  status: "idle" as const,
                  updated_at: 1,
                },
              ]
            : []),
        ],
        first_id: "sidebar-session",
        last_id: "sidebar-session",
        has_more: false,
      },
    ],
    pageParams: [undefined],
  });
  const sidebarIds = () =>
    client
      .getQueryData<ConversationsInfiniteData>(sidebarKey)
      ?.pages.flatMap((page) => page.data.map((item) => item.id));
  const expectedSidebarIds = initialReadFails
    ? ["sidebar-session", "card-session"]
    : ["sidebar-session"];
  function App({ cards = true, readable = false }: { cards?: boolean; readable?: boolean }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/projects/Demo"]}>
          <TooltipProvider>
            <SessionUpdatesProvider>
              {cards && (
                <FactoryTicketRoles
                  projectId="demo"
                  ticketId="ticket"
                  labels={[]}
                  ask={null}
                  viewerId={null}
                />
              )}
              {readable && <Readable />}
            </SessionUpdatesProvider>
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  const view = render(<App readable={initialReadFails} />);
  if (coldOff) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_010);
    });
    expect(requests.filter((path) => path === "/v1/sessions/card-session")).toHaveLength(0);
    await act(async () => {
      finishInfo(new Response(JSON.stringify({ features: { reduced_ui_polling: false } })));
      await boot;
    });
  }
  if (insertAfterUnmount) {
    await act(async () => {
      CardSocket.instances.at(-1)!.open();
    });
  }
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(310);
  });
  if (initialReadFails)
    expect(screen.getByTestId("factory-role-status")).toHaveTextContent("Unavailable");
  else expect(screen.getByTestId("factory-role-status")).toBeEmptyDOMElement();
  const socket = CardSocket.instances.at(-1)!;
  if (insertAfterUnmount) {
    // A watches the sidebar; B adds the card; C removes its last observer.
    view.rerender(<App cards={false} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(socket.sent.map((watch) => watch.session_ids)).toEqual([
      ["sidebar-session"],
      ["sidebar-session", "card-session"],
      ["sidebar-session"],
    ]);
    const sidebar = client.getQueryData<ConversationsInfiniteData>(sidebarKey)!.pages[0].data[0];
    await act(async () => {
      socket.emit({ type: "snapshot", items: [sidebar] });
    });
    expect.soft(sidebarIds()).toEqual(["sidebar-session"]);
    expect.soft(recentlyCreatedSessions.has("card-session")).toBe(false);
    await act(async () => {
      socket.emit({ type: "snapshot", items: [sidebar, row()] });
    });
    expect.soft(sidebarIds()).toEqual(["sidebar-session"]);
    expect.soft(recentlyCreatedSessions.has("card-session")).toBe(false);
    await act(async () => {
      socket.emit({ type: "changed", items: [{ ...row(), status: "running" }] });
      socket.emit({ type: "snapshot", items: [sidebar] });
    });
    expect.soft(sidebarIds()).toEqual(["sidebar-session"]);
    expect.soft(recentlyCreatedSessions.has("card-session")).toBe(false);
    if (insertAfterUnmount === "list") {
      await act(async () => {
        await client.fetchQuery({
          queryKey: sidebarKey,
          queryFn: async () => ({
            pages: [
              await fetchConversationsPage({
                searchQuery: "",
                includeArchived: false,
                queryClient: client,
              }),
            ],
            pageParams: [undefined],
          }),
          staleTime: 0,
        });
      });
    } else {
      // After C, an unsolicited announcement is normal sidebar discovery.
      await act(async () => {
        socket.emit({ type: "changed", items: [row()] });
      });
    }
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(sidebarIds()).toEqual(
      insertAfterUnmount === "list"
        ? ["sidebar-session", "card-session"]
        : ["card-session", "sidebar-session"],
    );
    expect(recentlyCreatedSessions.has("card-session")).toBe(insertAfterUnmount === "discovery");
    expect(socket.sent.at(-1)?.session_ids).toContain("card-session");
    client.clear();
    return;
  }
  await act(async () => {
    socket.open();
    socket.emit({
      type: "snapshot",
      items: reducedPolling ? [row()] : [{ ...row(), id: "sidebar-session" }],
    });
  });
  expect.soft(sidebarIds()).toEqual(expectedSidebarIds);
  expect.soft(recentlyCreatedSessions.has("card-session")).toBe(false);
  const reads = () => requests.filter((path) => path === "/v1/sessions/card-session").length;
  const seedReads = reads();
  if (!reducedPolling) {
    expect(initialReadFails).toBe(false);
    expect(CardSocket.instances).toHaveLength(1);
    expect(seedReads).toBe(1);
    expect(socket.sent.at(-1)?.session_ids).not.toContain("card-session");
    view.rerender(<App readable />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(reads()).toBe(2);
    expect(client.getQueryData(["factory", "session-readable", "card-session"])).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(reads()).toBe(4);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(reads()).toBe(6);
    expect(socket.sent.every((watch) => !watch.session_ids.includes("card-session"))).toBe(true);
    view.unmount();
    client.clear();
    return;
  }
  if (initialReadFails) {
    failRead = false;
    expect(screen.getByLabelText("Session readable")).toHaveTextContent("false");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_010);
    });
    expect.soft(reads()).toBe(seedReads + 1);
    expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("true");
  }
  const initialReads = reads();
  expect(initialReads).toBe(initialReadFails ? seedReads + 1 : 1);
  view.rerender(<App readable />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  expect(screen.getByLabelText("Session readable")).toHaveTextContent("true");
  expect.soft(reads()).toBe(initialReads);
  expect.soft(socket.sent.at(-1)?.session_ids).toContain("card-session");
  if (livePolicy) {
    const socketCount = CardSocket.instances.length;
    expect(document.visibilityState).not.toBe("hidden");
    serverPolicy = false;
    vi.setSystemTime(Date.now() + 600_001);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(300);
      socket.emit({ type: "snapshot", items: [{ ...row(), id: "sidebar-session" }] });
    });
    expect(socket.sent.at(-1)?.session_ids).not.toContain("card-session");
    expect(client.getQueryData(["factory", "session-readable", "card-session"])).toBe(true);
    const offReads = reads();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(reads()).toBe(offReads + 2);
    serverPolicy = true;
    vi.setSystemTime(Date.now() + 600_001);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(300);
      socket.emit({ type: "snapshot", items: [{ ...row(), status: "running" }] });
    });
    expect(socket.sent.at(-1)?.session_ids).toContain("card-session");
    expect(
      client
        .getQueryCache()
        .find({ queryKey: ["factory", "session-readable", "card-session"], exact: true })
        ?.isActive(),
    ).toBe(false);
    const onReads = reads();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(reads()).toBe(onReads);
    expect(CardSocket.instances).toHaveLength(socketCount);
    expect(screen.getByLabelText("Session readable")).toHaveTextContent("true");
    expect(screen.getByLabelText("Session running")).toBeVisible();
    expect(screen.getByTestId("running-dot")).toHaveClass("animate-spin");
    expect(screen.queryByText("Running", { exact: true })).toBeNull();
    view.unmount();
    client.clear();
    return;
  }
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect.soft(reads()).toBe(initialReads);
  status = "error";
  await act(async () => {
    socket.emit({ type: "changed", items: [row()] });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect(screen.getByTestId("factory-role-status")).toHaveTextContent("Error");
  expect.soft(reads()).toBe(initialReads);
  // A connected socket can omit the card when the server caps the watch-set.
  await act(async () => {
    socket.emit({ type: "snapshot", items: [] });
    socket.emit({ type: "changed", items: [row()] });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_010);
  });
  expect(reads()).toBe(initialReads + 1);
  await act(async () => {
    socket.emit({ type: "snapshot", items: [row()] });
  });
  const beforeDisconnect = reads();
  await act(async () => {
    socket.close();
  });
  status = "idle";
  await act(async () => {
    await vi.advanceTimersByTimeAsync(29_000);
  });
  expect(reads()).toBe(beforeDisconnect);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1_010);
  });
  expect(reads()).toBe(beforeDisconnect + 1);
  expect(screen.getByTestId("factory-role-status")).toBeEmptyDOMElement();
  view.rerender(<App cards={false} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  const reconnect = CardSocket.instances.at(-1)!;
  await act(async () => {
    reconnect.open();
  });
  if (initialReadFails) expect(reconnect.sent.at(-1)?.session_ids).toContain("card-session");
  else expect(reconnect.sent.at(-1)?.session_ids).not.toContain("card-session");
  expect(sidebarIds()).toEqual(expectedSidebarIds);
  client.clear();
}

it("keeps main's polling and separate readability with the flag off on a cold load", () =>
  cardSocketJourney(false, undefined, false));

it.each([false, true])(
  "streams cards and preserves the fallback (initial read fails: %s)",
  (initialReadFails) => cardSocketJourney(initialReadFails),
);

it("switches mounted card and panel polling on, off and on after shared refreshes", () =>
  cardSocketJourney(false, undefined, true, true));

it.each(["list", "discovery"] as const)(
  "isolates queued card frames after unmount and permits a legitimate %s insert",
  (source) => cardSocketJourney(false, source),
);

// A shared cache write clears query errors, which can silently undo a denied GET.
it("keeps file context denied through optimistic mute and rollback until a GET succeeds", async () => {
  const id = "denied-session";
  const row = { id, object: "conversation", title: "Cached session", created_at: 1, labels: {} };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = ["conversation-backfill", id];
  client.setQueryData(key, row, { updatedAt: 0 });
  client.setQueryData(["conversations", "", false], {
    pages: [{ data: [row], has_more: false }],
    pageParams: [undefined],
  });
  let readable = true;
  let finishMute!: (response: Response) => void;
  vi.stubGlobal("fetch", async (input: string | Request, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (init?.method === "PATCH") {
      return new Promise<Response>((resolve) => {
        finishMute = resolve;
      });
    }
    if (url.pathname === `/v1/sessions/${id}`) {
      return new Response(JSON.stringify(readable ? row : { detail: "Forbidden" }), {
        status: readable ? 200 : 403,
      });
    }
    if (url.pathname.includes("/resources/environments/")) {
      return new Response(
        JSON.stringify(
          url.pathname.endsWith("/filesystem")
            ? {
                object: "list",
                base: "/workspace",
                data: [{ id: "login.py", name: "login.py", path: "login.py", type: "file" }],
                has_more: false,
              }
            : { metadata: { root: "/workspace", home: "/home/demo" } },
        ),
      );
    }
    return new Response("{}");
  });
  function PanelFileContext() {
    const canRead = useSessionReadable(id);
    const mute = useSetConversationMuted();
    const location = useLocation();
    return (
      <>
        <output aria-label="Session readable">{String(canRead)}</output>
        <output aria-label="Mute status">{mute.status}</output>
        <output aria-label="Location">{location.pathname + location.search}</output>
        <button type="button" onClick={() => mute.mutate({ id, muted: true })}>
          Mute
        </button>
        <TicketMarkdown sessionId={canRead ? id : null}>
          {"[Implementation](/workspace/login.py)"}
        </TicketMarkdown>
      </>
    );
  }
  await pollingPolicy(true);
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider>
          <PanelFileContext />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: "Implementation" });
  readable = false;
  await act(async () => {
    await client.invalidateQueries({ queryKey: key });
  });
  await waitFor(() => expect(client.getQueryState(key)?.error?.message).toMatch(/^403/));
  expect(screen.getByLabelText("Session readable")).toHaveTextContent("false");
  fireEvent.click(screen.getByRole("button", { name: "Mute" }));
  await waitFor(() => expect(screen.getByLabelText("Mute status")).toHaveTextContent("pending"));
  expect(
    client.getQueryData<{ labels: Record<string, string> }>(key)?.labels[MUTED_LABEL_KEY],
  ).toBe("1");
  expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("false");
  expect.soft(screen.queryByRole("button", { name: "Implementation" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Implementation"));
  expect.soft(screen.getByLabelText("Location")).toHaveTextContent(/^\/$/);
  await act(async () => finishMute(new Response("{}", { status: 500 })));
  await waitFor(() => expect(screen.getByLabelText("Mute status")).toHaveTextContent("error"));
  expect(
    client.getQueryData<{ labels: Record<string, string> }>(key)?.labels[MUTED_LABEL_KEY],
  ).toBeUndefined();
  expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("false");
  expect.soft(screen.queryByRole("button", { name: "Implementation" })).not.toBeInTheDocument();
  readable = true;
  await act(async () => {
    await client.invalidateQueries({ queryKey: key });
  });
  expect(screen.getByLabelText("Session readable")).toHaveTextContent("true");
  fireEvent.click(await screen.findByRole("button", { name: "Implementation" }));
  expect(screen.getByLabelText("Location")).toHaveTextContent("/c/denied-session?file=login.py");
  view.unmount();
  client.clear();
});

// Streamed patches must neither starve validation nor authorize a cancelled older success.
it.each([false, true])(
  "preserves validation and polling (continuous frames: %s)",
  async (continuous) => {
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", CardSocket);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const id = "card-session";
    const key = ["conversation-backfill", id];
    const row = {
      id,
      object: "conversation",
      title: "Cached session",
      created_at: 1,
      updated_at: 1,
      labels: {},
      permission_level: 100,
      status: "idle",
    };
    if (!continuous) client.setQueryData(key, row, { updatedAt: 0 });
    client.setQueryData(["conversations", "", false], {
      pages: [{ data: continuous ? [] : [row], first_id: id, last_id: id, has_more: false }],
      pageParams: [undefined],
    });
    let reads = 0;
    let finishOld!: (response: Response) => void;
    vi.stubGlobal("fetch", async (input: string | Request) => {
      const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
      if (url.pathname !== `/v1/sessions/${id}`) return new Response("{}");
      reads++;
      if (continuous) {
        const snapshot = { ...row, archived: false };
        return new Promise<Response>((resolve) => {
          setTimeout(() => resolve(new Response(JSON.stringify(snapshot))), 6_000);
        });
      }
      if (reads === 1) {
        return new Promise<Response>((resolve) => {
          finishOld = resolve;
        });
      }
      return new Response("{}", { status: 403 });
    });
    function App() {
      return (
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/projects/Demo"]}>
            <SessionUpdatesProvider>
              <Readable />
            </SessionUpdatesProvider>
          </MemoryRouter>
        </QueryClientProvider>
      );
    }
    await pollingPolicy(true);
    const view = render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(reads).toBe(1);
    const socket = CardSocket.instances.at(-1)!;
    if (continuous) {
      await act(async () => {
        socket.open();
        socket.emit({ type: "snapshot", items: [row] });
      });
      const frame = { ...row, archived: true, status: "running", title: "Streamed title" };
      await act(async () => {
        await vi.advanceTimersByTimeAsync(4_000);
        socket.emit({ type: "changed", items: [frame] });
        await vi.advanceTimersByTimeAsync(2_000);
      });
      expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("true");
      expect
        .soft(client.getQueryData(key))
        .toMatchObject({ archived: true, status: "running", title: "Streamed title" });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
        socket.emit({ type: "changed", items: [{ ...frame, title: "Second frame" }] });
        await vi.advanceTimersByTimeAsync(4_000);
        socket.emit({ type: "changed", items: [{ ...frame, title: "Third frame" }] });
      });
      expect(reads).toBe(1);
      expect(screen.getByLabelText("Session readable")).toHaveTextContent("true");
      expect(client.getQueryData(key)).toMatchObject({ archived: true, title: "Third frame" });
      view.unmount();
      client.clear();
      return;
    }
    await act(async () => {
      await client.cancelQueries({ queryKey: key });
      await client.refetchQueries({ queryKey: key });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(reads).toBe(2);
    expect(client.getQueryState(key)?.error?.message).toMatch(/^403/);
    await act(async () => {
      finishOld(new Response(JSON.stringify(row)));
      await vi.advanceTimersByTimeAsync(0);
    });
    view.rerender(<App />);
    expect(client.getQueryState(key)?.error?.message).toMatch(/^403/);
    expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("false");
    await act(async () => {
      // A normal cache patch clears the query error, but cannot authorize reads.
      socket.open();
      socket.emit({ type: "snapshot", items: [{ ...row, status: "running" }] });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(client.getQueryState(key)?.error).toBeNull();
    expect.soft(screen.getByLabelText("Session readable")).toHaveTextContent("false");
    const beforeFallback = reads;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_010);
    });
    expect(reads).toBe(beforeFallback + 1);
    expect(screen.getByLabelText("Session readable")).toHaveTextContent("false");
    view.unmount();
    client.clear();
  },
);

// A freshly remembered row has no GET provenance when a previously null id activates.
it("validates a freshly remembered session immediately when its id activates", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const id = "remembered-session";
  const row = conversation(id);
  let reads = 0;
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (url.pathname === `/v1/sessions/${id}`) {
      reads++;
      return new Response(JSON.stringify(row));
    }
    return new Response("{}");
  });
  await pollingPolicy(true);
  rememberOpenSessionRow(client, row);
  expect(client.getQueryState(["conversation-backfill", id])?.dataUpdatedAt).toBeGreaterThan(0);
  function App({ sessionId }: { sessionId: string | null }) {
    return (
      <QueryClientProvider client={client}>
        <Readable sessionId={sessionId} />
      </QueryClientProvider>
    );
  }
  const view = render(<App sessionId={null} />);
  expect(reads).toBe(0);
  view.rerender(<App sessionId={id} />);
  await waitFor(() => expect(screen.getByLabelText("Session readable")).toHaveTextContent("true"));
  expect(reads).toBe(1);
  view.unmount();
  client.clear();
});

it("truncates long names and descriptions while exposing their complete text", async () => {
  const user = userEvent.setup();
  const { client, unmount, title, description, reviewerName, helper } = await renderRoleRows();
  for (const text of [title, description, reviewerName]) {
    expect(screen.getByText(text)).toHaveClass("truncate", "min-w-0");
  }
  expect(helper).toHaveAccessibleName(new RegExp(title));
  expect(screen.getByRole("link", { name: new RegExp(description) })).toHaveAccessibleName(
    new RegExp(description),
  );
  await user.tab();
  expect(screen.getByRole("link", { name: new RegExp(description) })).toHaveFocus();
  expect(await screen.findByRole("tooltip")).toHaveTextContent(`Lead ${description}`);
  await user.tab();
  expect(helper).toHaveFocus();
  const tooltip = await screen.findByRole("tooltip");
  expect(tooltip).toHaveTextContent(`${title} Implements the fix`);
  expect(tooltip.closest('[data-slot="tooltip-content"]')).toHaveClass(
    "max-w-72",
    "whitespace-pre-wrap",
    "wrap-anywhere",
  );
  await user.click(tooltip);
  expect(screen.getByLabelText("Location")).toHaveTextContent(/^\/$/);
  unmount();
  client.clear();
});

it("exposes an unbound role's full name and description by tabbing to its row", async () => {
  const user = userEvent.setup();
  const { client, unmount, reviewerName } = await renderRoleRows();
  await user.tab();
  await user.tab();
  await user.tab();
  const row = screen.getByText(reviewerName).closest('[data-testid="factory-role-card"]');
  expect(row).toHaveFocus();
  expect(row).toHaveAttribute("tabindex", "0");
  expect(row).toHaveClass("focus-visible:ring-2", "focus-visible:ring-ring");
  const tooltip = await screen.findByRole("tooltip");
  expect(tooltip).toHaveTextContent(`${reviewerName} Assigned to this ticket`);
  expect(tooltip.closest('[data-slot="tooltip-content"]')).toHaveClass(
    "max-w-72",
    "whitespace-pre-wrap",
    "wrap-anywhere",
  );
  unmount();
  client.clear();
});

it.each([null, "codex-native"])(
  "aligns name and status on the first narrow row through idle and running states (%s harness)",
  async (harness) => {
    const { client, unmount, helper, title } = await renderRoleRows(undefined, harness);
    expect(helper).toHaveTextContent(title);
    if (harness) {
      expect(helper.querySelector('[data-harness-icon="codex"]')).toHaveClass("size-5");
      expect(helper.querySelector(".lucide-bot")).toBeNull();
    } else {
      expect(helper.querySelector("[data-harness-icon]")).toBeNull();
      expect(helper.querySelector(".lucide-bot")).not.toBeNull();
    }
    const list = screen.getByRole("list");
    expect(list).toHaveClass(
      "grid",
      "grid-cols-[minmax(0,1fr)_auto]",
      "@xl/roles:grid-cols-[minmax(0,1fr)_minmax(0,1.5fr)_auto]",
    );
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    const statuses = rows.map((row) => within(row).getByTestId("factory-role-status"));
    expect(statuses[0]).toBeEmptyDOMElement();
    expect(statuses[2]).toHaveTextContent(/^No session$/);
    expect(within(list).queryByText("Idle", { exact: true })).not.toBeInTheDocument();
    expect(statuses[1]).toBeEmptyDOMElement();
    expect(helper).toHaveAccessibleName(new RegExp(`^${title}\\s*Implements the fix$`));
    act(() => {
      client.setQueryData<ReturnType<typeof conversation>>(
        ["conversation-backfill", "helper-session"],
        (previous) => previous && { ...previous, status: "running" },
      );
    });
    await waitFor(() =>
      expect(within(statuses[1]).getByRole("img", { name: "Session running" })).toBeVisible(),
    );
    expect(within(statuses[1]).getByTestId("running-dot")).toHaveClass("animate-spin");
    expect(within(statuses[1]).queryByText("Running", { exact: true })).not.toBeInTheDocument();
    expect(helper).toHaveAccessibleName(
      new RegExp(`^${title}\\s*Implements the fix\\s*Session running$`),
    );
    for (const row of rows) {
      expect(row).toHaveClass("col-span-full", "grid-cols-subgrid", "min-w-0");
      const card = within(row).getByTestId("factory-role-card");
      expect(card).toHaveClass("grid-cols-subgrid");
      const name = card.children[0];
      expect(name).toHaveClass("col-start-1", "row-start-1", "min-w-0");
      expect(card.children[1]).toHaveClass("row-start-2", "col-span-full", "truncate");
      expect(card.children).toHaveLength(3);
      expect(within(row).queryByTestId("factory-role-action")).not.toBeInTheDocument();
    }
    for (const status of statuses) {
      expect(status.className).toBe(statuses[0].className);
      expect(status).not.toHaveClass("text-brand-accent");
      expect(status).toHaveClass(
        "col-start-2",
        "row-start-1",
        "shrink-0",
        "whitespace-nowrap",
        "justify-end",
        "text-right",
        "@xl/roles:col-start-3",
      );
    }
    expect(within(list).queryByText("Open chat")).not.toBeInTheDocument();
    expect(within(list).queryByText("Respond")).not.toBeInTheDocument();
    expect(within(rows[2]).queryByRole("link")).not.toBeInTheDocument();
    unmount();
    client.clear();
  },
);

it("opens a session by clicking its row", async () => {
  const user = userEvent.setup();
  const { client, unmount, helper } = await renderRoleRows();
  await user.click(helper);
  expect(screen.getByLabelText("Location")).toHaveTextContent(/^\/c\/helper-session$/);
  unmount();
  client.clear();
});

it.each([
  // The ticket's question is answered on the ticket, so its asker's chat isn't highlighted.
  ["question", "Asked you a question", false],
  ["others-question", "Asked a question", false],
  ["approval", "Needs response", true],
  ["terminal", "May need input", true],
  ["terminal-question", "May need input", true],
  ["approval-question", "Needs response", true],
] as const)(
  "shows a session's own pending prompt, or that it asked the ticket's question, for a pending %s",
  async (reason, expectedStatus, highlighted) => {
    const { client, unmount, helper } = await renderRoleRows(reason);
    const status = within(helper).getByTestId("factory-role-status");
    await waitFor(() => expect(status).toHaveTextContent(new RegExp(`^${expectedStatus}$`)));
    expect(helper.classList.contains("bg-brand-accent/10")).toBe(highlighted);
    expect(status.classList.contains("text-brand-accent")).toBe(highlighted);
    expect(status.classList.contains("text-muted-foreground")).toBe(!highlighted);
    expect(helper).toHaveAccessibleName(new RegExp(expectedStatus));
    expect(within(helper).queryByText("Respond")).not.toBeInTheDocument();
    expect(within(helper).queryByTestId("factory-role-action")).not.toBeInTheDocument();
    unmount();
    client.clear();
  },
);

async function renderSummaryRoster(
  summaries: boolean,
  reducedPolling: boolean,
  denied = false,
  { deferred = false }: { deferred?: boolean } = {},
) {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", CardSocket);
  const requests: URL[] = [];
  const rows = Array.from({ length: 10 }, (_, index) => ({
    ...conversation(`summary-${index}`, { title: `Session ${index}`, runner_online: true }),
    agent_id: "agent",
    pending_elicitations: [],
  }));
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    requests.push(url);
    if (url.pathname.startsWith("/v1/sessions/")) {
      const row = rows.find((item) => url.pathname === `/v1/sessions/${item.id}`);
      return denied && row === rows[0]
        ? new Response("{}", { status: 403 })
        : new Response(
            JSON.stringify(
              deferred && row === rows[0]
                ? { ...row, status: "running", title: "Current detail state" }
                : row,
            ),
          );
    }
    if (url.pathname.endsWith("/tickets/ticket/sessions")) {
      await new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
    }
    return new Response(
      JSON.stringify(
        url.pathname.endsWith("/identities")
          ? {
              data: [{ id: "lead", name: "Lead", is_lead: true, active_session_id: rows[0].id }],
              next_cursor: null,
            }
          : url.pathname.endsWith("/sessions")
            ? {
                data: rows.map((row, index) => ({
                  session_id: row.id,
                  involvement: "Linked work",
                  redacted: denied && index === 0,
                  ...(summaries && url.searchParams.get("summaries") === "true"
                    ? { session: (denied || deferred) && index === 0 ? null : row }
                    : {}),
                })),
                next_cursor: null,
              }
            : {},
      ),
    );
  });
  await pollingPolicy(reducedPolling);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const mount = () =>
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SessionUpdatesProvider>
            <TooltipProvider>
              <FactoryTicketRoles
                projectId="demo"
                ticketId="ticket"
                labels={[]}
                ask={null}
                viewerId="viewer"
              />
            </TooltipProvider>
          </SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  const view = mount();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  expect(screen.getAllByTestId("factory-role-card")).toHaveLength(10);
  const detailRequests = () => requests.filter((url) => url.pathname.startsWith("/v1/sessions/"));
  return { ...view, mount, client, requests, detailRequests, rows };
}

it.each([false, true])(
  "seeds ten roster cards without mount reads (reduced polling: %s)",
  async (reduced) => {
    /** Authorized summaries eliminate mount requests while keeping fallback polling. */
    const { client, unmount, detailRequests, requests } = await renderSummaryRoster(true, reduced);
    expect(detailRequests()).toHaveLength(0);
    const rosterRequests = requests.filter((url) =>
      url.pathname.endsWith("/tickets/ticket/sessions"),
    );
    expect(rosterRequests).toHaveLength(1);
    expect(rosterRequests[0].searchParams.get("names")).toBe("true");
    expect(rosterRequests[0].searchParams.get("summaries")).toBe("true");
    expect(screen.getByRole("link", { name: /Session 9/ })).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_010);
    });
    expect(detailRequests()).toHaveLength(10);
    unmount();
    client.clear();
  },
);

it("keeps a null roster summary unavailable through the existing denied read", async () => {
  /** Null summaries retain the card's denied request and unavailable presentation. */
  const { client, unmount, detailRequests } = await renderSummaryRoster(true, true, true);
  expect(detailRequests().map((url) => url.pathname)).toEqual(["/v1/sessions/summary-0"]);
  expect(screen.getAllByTestId("factory-role-status")[0]).toHaveTextContent("Unavailable");
  unmount();
  client.clear();
});

it("fetches every card when an older roster omits summaries", async () => {
  /** Missing summary fields keep the per-card mount fetch used with older servers. */
  const { client, unmount, detailRequests } = await renderSummaryRoster(false, true);
  expect(detailRequests()).toHaveLength(10);
  expect(screen.getByRole("link", { name: /Session 9/ })).toBeInTheDocument();
  unmount();
  client.clear();
});

it("applies stream updates to seeded cards and suppresses only their fallback polls", async () => {
  /** Seeded reads establish readability so watched cards retain reduced polling. */
  const { client, unmount, detailRequests, rows } = await renderSummaryRoster(true, true);
  expect(detailRequests()).toHaveLength(0);
  const socket = CardSocket.instances.at(-1)!;
  await act(async () => {
    socket.open();
    socket.emit({ type: "snapshot", items: [{ ...rows[1], title: "Streamed session" }] });
    await vi.advanceTimersByTimeAsync(300);
  });
  expect(screen.getByRole("link", { name: /Streamed session/ })).toBeInTheDocument();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_010);
  });
  expect(detailRequests()).toHaveLength(9);
  expect(detailRequests().some((url) => url.pathname === "/v1/sessions/summary-1")).toBe(false);
  unmount();
  client.clear();
});

it("loads a readable null summary from the card's current detail read", async () => {
  /** A deferred readable snapshot falls back to detail without becoming unavailable. */
  const { client, unmount, detailRequests } = await renderSummaryRoster(true, true, false, {
    deferred: true,
  });
  expect(detailRequests().map((url) => url.pathname)).toEqual(["/v1/sessions/summary-0"]);
  expect(client.getQueryData(["conversation-backfill", "summary-0"])).toMatchObject({
    id: "summary-0",
    title: "Current detail state",
    status: "running",
  });
  expect(
    within(screen.getByRole("link", { name: /Lead/ })).getByTestId("factory-role-status"),
  ).not.toHaveTextContent(/Unavailable|Loading/);
  unmount();
  client.clear();
});

it.each(["refetch", "invalidate"] as const)(
  "keeps seeded cards when a roster %s reads links only",
  async (operation) => {
    /** Only the first roster read asks for names and snapshots, and later reads keep card data. */
    const { client, unmount, requests, detailRequests } = await renderSummaryRoster(true, true);
    const cardKey = ["conversation-backfill", "summary-0"];
    const before = client.getQueryState(cardKey)!;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
      const read =
        operation === "refetch"
          ? client.refetchQueries({
              queryKey: [...factoryKeys.ticket("demo", "ticket"), "sessions"],
            })
          : client.invalidateQueries({ queryKey: factoryKeys.ticket("demo", "ticket") });
      await vi.advanceTimersByTimeAsync(300);
      await read;
    });
    const rosters = requests.filter((url) => url.pathname.endsWith("/tickets/ticket/sessions"));
    expect(rosters.map((url) => url.searchParams.get("summaries"))).toEqual(["true", null]);
    expect(rosters.map((url) => url.searchParams.get("names"))).toEqual(["true", null]);
    expect(detailRequests()).toHaveLength(0);
    expect(client.getQueryData(cardKey)).toBe(before.data);
    expect(client.getQueryState(cardKey)!.dataUpdatedAt).toBe(before.dataUpdatedAt);
    unmount();
    client.clear();
  },
);

it.each([1_000, 60_000])(
  "reopens a cached roster after %i ms without rebuilding summaries or duplicating card reads",
  async (elapsed) => {
    /** Cached reopens read links only, and each stale card gets at most its ordinary detail read. */
    const { client, mount, unmount, requests, detailRequests, rows } = await renderSummaryRoster(
      true,
      true,
    );
    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(elapsed);
    });
    const reopened = mount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    const rosters = requests.filter((url) => url.pathname.endsWith("/tickets/ticket/sessions"));
    expect(rosters.map((url) => url.searchParams.get("summaries"))).toEqual(["true", null]);
    expect(rosters.map((url) => url.searchParams.get("names"))).toEqual(["true", null]);
    expect(
      detailRequests()
        .map((url) => url.pathname)
        .sort(),
    ).toEqual(elapsed < 30_000 ? [] : rows.map((row) => `/v1/sessions/${row.id}`).sort());
    expect(screen.getAllByTestId("factory-role-card")).toHaveLength(10);
    reopened.unmount();
    client.clear();
  },
);
