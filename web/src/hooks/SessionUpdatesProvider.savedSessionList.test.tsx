// The saved session list against SessionUpdatesProvider: rows shown from it
// must not start the updates stream or pick its routing host, and streamed
// changes must reach it.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { readSavedSessionList } from "@/lib/savedSessionList";
import { clearRecentlyCreated } from "@/lib/sessionListCache";
import { isModalHostResolved, modalHostId } from "@/lib/sessionHost";
import type { SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import { sessionRowsPage } from "@/lib/sidebarData";
import { SessionUpdatesProvider } from "./SessionUpdatesProvider";
import { clearSessionTombstones, type Conversation } from "./useConversations";
import { SidebarDataProvider, useSidebarData } from "./useSidebarData";
import { seedSavedSessionList } from "@/test/savedSessionListSeed";
import { WIRE_STREAMED_ROW, wireListRow } from "@/test/sessionListWire";

const socket = vi.hoisted(() => ({
  start: vi.fn(),
  refreshRouting: vi.fn(),
  listeners: new Set<(frame: SessionUpdatesFrame) => void>(),
}));
vi.mock("@/lib/sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: {
    start: () => socket.start(),
    refreshRouting: () => socket.refreshRouting(),
    stop: vi.fn(),
    setWatched: vi.fn(),
    subscribe: (listener: (frame: SessionUpdatesFrame) => void) => {
      socket.listeners.add(listener);
      return () => socket.listeners.delete(listener);
    },
    subscribeStatus: () => () => {},
    isConnected: () => false,
  },
}));
vi.mock("./useViewerId", () => ({ useViewerId: () => "alice" }));

function row(id: string, hostId: string): Conversation {
  return wireListRow(id, { created_at: 1, updated_at: 1, host_id: hostId });
}

let ownListUp = false;
const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const { pathname, searchParams } = new URL(String(input), "http://localhost");
  const ownList =
    pathname === "/v1/sessions" &&
    searchParams.get("visibility") === "mine" &&
    searchParams.get("pinned") !== "true";
  if (ownList && !ownListUp) return new Response("{}", { status: 503 });
  return Response.json(sessionRowsPage(ownList ? [row("live", "host_live")] : []));
});

let client: QueryClient;
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SidebarDataProvider>
          <SessionUpdatesProvider>{children}</SessionUpdatesProvider>
        </SidebarDataProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

const pushFrame = (frame: SessionUpdatesFrame) =>
  act(() => socket.listeners.forEach((listener) => listener(frame)));
const savedTitles = () => {
  window.dispatchEvent(new Event("pagehide"));
  return readSavedSessionList("alice")?.map((saved) => saved.title);
};

beforeEach(() => {
  localStorage.clear();
  ownListUp = false;
  socket.start.mockClear();
  socket.refreshRouting.mockClear();
  client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0, gcTime: Infinity } } });
  seedSavedSessionList("alice", [row("saved", "host_saved")]);
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  client.clear();
  clearSessionTombstones();
  clearRecentlyCreated();
  vi.unstubAllGlobals();
  localStorage.clear();
});

it("starts session updates without the list but picks their host only from a fetched list", async () => {
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.mine.isError).toBe(true));
  const listed = () => result.current.sessionList.mine.data?.pages[0].data.map((item) => item.id);
  expect(listed()).toEqual(["saved"]);
  expect(socket.start).toHaveBeenCalledOnce();
  expect(socket.refreshRouting).not.toHaveBeenCalled();
  expect(isModalHostResolved()).toBe(false);

  ownListUp = true;
  await act(async () => {
    await result.current.mine.refetch();
  });
  await waitFor(() => expect(socket.refreshRouting).toHaveBeenCalledOnce());
  expect(socket.start).toHaveBeenCalledOnce();
  expect(modalHostId()).toBe("host_live");
  expect(result.current.mine.savedData).toBeUndefined();
  expect(listed()).toEqual(["live"]);
});

it("saves streamed changes and removals", async () => {
  ownListUp = true;
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.mine.isSuccess).toBe(true));
  expect(savedTitles()).toEqual(["live"]);
  pushFrame({ type: "changed", items: [{ id: "live", title: "Streamed" }] });
  expect(savedTitles()).toEqual(["Streamed"]);
  // A new session arrives as the stream sends rows: every field, nulls included.
  pushFrame({ type: "changed", items: [{ ...WIRE_STREAMED_ROW, title: "New" }] });
  expect(savedTitles()).toEqual(["New", "Streamed"]);
  pushFrame({ type: "removed", ids: ["live", WIRE_STREAMED_ROW.id] });
  expect(savedTitles()).toEqual([]);
});
