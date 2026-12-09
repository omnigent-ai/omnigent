// Guards card freshness and request budgets without changing sidebar membership or retaining watches.
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { recentlyCreatedSessions, type ConversationsInfiniteData } from "@/lib/sessionListCache";
import { FactoryTicketRoles, useSessionReadable } from "./FactoryTicketRoles";

// Only the browser transport is replaced; the socket, cache and components run together.
class CardSocket {
  static OPEN = 1;
  static instances: CardSocket[] = [];
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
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
    this.onclose?.();
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

function Readable() {
  return (
    <output aria-label="Session readable">{String(useSessionReadable("card-session"))}</output>
  );
}

afterEach(() => {
  cleanup();
  sessionUpdatesSocket.stop();
  CardSocket.instances = [];
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("streams off-sidebar cards without session GETs, shares readable checks, and polls after disconnect", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", CardSocket);
  const requests: string[] = [];
  let status = "idle";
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
  function App({ cards = true, readable = false }: { cards?: boolean; readable?: boolean }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/projects/Demo"]}>
          <SessionUpdatesProvider>
            {cards && (
              <FactoryTicketRoles projectId="demo" ticketId="ticket" labels={[]} ask={null} />
            )}
            {readable && <Readable />}
          </SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  const view = render(<App />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(310);
  });
  expect(screen.getByTestId("factory-role-status")).toHaveTextContent("Idle");
  const socket = CardSocket.instances.at(-1)!;
  await act(async () => {
    socket.open();
    socket.emit({ type: "snapshot", items: [row()] });
  });
  expect.soft(sidebarIds()).toEqual(["sidebar-session"]);
  expect.soft(recentlyCreatedSessions.has("card-session")).toBe(false);
  const reads = () => requests.filter((path) => path === "/v1/sessions/card-session").length;
  const initialReads = reads();
  expect(initialReads).toBe(1);
  view.rerender(<App readable />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  expect(screen.getByLabelText("Session readable")).toHaveTextContent("true");
  expect.soft(reads()).toBe(initialReads);
  expect.soft(socket.sent.at(-1)?.session_ids).toContain("card-session");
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
  expect(screen.getByTestId("factory-role-status")).toHaveTextContent("Idle");
  view.rerender(<App cards={false} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(300);
  });
  const reconnect = CardSocket.instances.at(-1)!;
  await act(async () => {
    reconnect.open();
  });
  expect(reconnect.sent.at(-1)?.session_ids).not.toContain("card-session");
  expect(sidebarIds()).toEqual(["sidebar-session"]);
  client.clear();
});
