// Guards request budgets across real socket transitions, which static interval tests can miss.
import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { resolveServerInfo } from "@/lib/capabilities";
import { resolveIdentity } from "@/lib/identity";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { sessionRowsPage } from "@/lib/sidebarData";
import { wireListRow } from "@/test/sessionListWire";
import { useProjects } from "./useConversations";
import { useScopeCache } from "./useScopeCache";

// Only the browser transport is replaced; the socket's subscription and watchdog stay real.
class BrowserSocket {
  static readonly OPEN = 1;
  static latest: BrowserSocket;
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  constructor() {
    BrowserSocket.latest = this;
  }
  send() {}
  close() {
    this.readyState = 3;
    this.onclose?.(new CloseEvent("close", { code: 1000, wasClean: true }));
  }
  open() {
    this.readyState = BrowserSocket.OPEN;
    this.onopen?.();
  }
  heartbeat() {
    this.onmessage?.({ data: JSON.stringify({ type: "heartbeat" }) } as MessageEvent);
  }
}

let client: QueryClient;
let requests: URL[];
let listStatus: number;
let serverReducedPolling: boolean;
let infoRequests: number;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(async () => {
  vi.useFakeTimers();
  localStorage.clear();
  focusManager.setFocused(true);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0, gcTime: Infinity } },
  });
  requests = [];
  listStatus = 200;
  serverReducedPolling = true;
  infoRequests = 0;
  vi.stubGlobal("WebSocket", BrowserSocket);
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/v1/info") {
      infoRequests++;
      return Response.json({ features: { reduced_ui_polling: serverReducedPolling } });
    }
    if (url.pathname === "/v1/me") return Response.json({ user_id: "alice" });
    if (url.pathname === "/v1/sessions/projects") {
      requests.push(url);
      return Response.json(
        listStatus === 200 ? [{ id: "project", name: "Project" }] : { detail: "List unavailable" },
        { status: listStatus },
      );
    }
    if (url.pathname === "/v1/sessions") {
      requests.push(url);
      if (listStatus !== 200)
        return Response.json({ detail: "List unavailable" }, { status: listStatus });
      const shared = url.searchParams.get("visibility") === "shared";
      return Response.json(
        sessionRowsPage([
          wireListRow("session", {
            owner: shared ? "bob" : "alice",
            permission_level: shared ? 1 : 4,
          }),
        ]),
      );
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  const info = await resolveServerInfo();
  info.features.reduced_ui_polling = true;
  await resolveIdentity();
});

afterEach(() => {
  cleanup();
  sessionUpdatesSocket.stop();
  client.clear();
  focusManager.setFocused(undefined);
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

async function connect() {
  await act(async () => {
    sessionUpdatesSocket.start();
  });
  await act(async () => {
    BrowserSocket.latest.open();
  });
  return BrowserSocket.latest;
}

async function advance(duration: number) {
  // Heartbeats keep this a connected interval instead of a watchdog outage.
  for (let elapsed = 0; elapsed < duration; elapsed += 30_000) {
    BrowserSocket.latest.heartbeat();
    // oxlint-disable-next-line no-await-in-loop
    await act(async () => {
      await vi.advanceTimersByTimeAsync(Math.min(30_000, duration - elapsed));
    });
  }
}

// A cached flag can otherwise strand an already-mounted list on its old cadence.
it("switches session and project polling on, off and on after stale show and reconnect triggers", async () => {
  let hidden = false;
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() =>
    hidden ? "hidden" : "visible",
  );
  await connect();
  renderHook(
    () => {
      useScopeCache("mine", 60_000);
      useProjects();
    },
    { wrapper },
  );
  await advance(60_001);
  expect(requests).toHaveLength(2);
  const initialInfoRequests = infoRequests;
  serverReducedPolling = false;
  hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await advance(240_001);
  await act(async () => {
    BrowserSocket.latest.close();
    BrowserSocket.latest.open();
  });
  expect(infoRequests).toBe(initialInfoRequests);
  hidden = false;
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
    BrowserSocket.latest.close();
    BrowserSocket.latest.open();
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(infoRequests).toBe(initialInfoRequests + 1);
  const afterShow = requests.length;
  await advance(60_000);
  expect(requests).toHaveLength(afterShow + 2);
  document.dispatchEvent(new Event("visibilitychange"));
  expect(infoRequests).toBe(initialInfoRequests + 1);
  await advance(240_001);
  serverReducedPolling = true;
  await act(async () => {
    BrowserSocket.latest.close();
    BrowserSocket.latest.open();
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(infoRequests).toBe(initialInfoRequests + 2);
  const afterReconnect = requests.length;
  await advance(60_000);
  expect(requests).toHaveLength(afterReconnect);
  await advance(240_000);
  expect(requests).toHaveLength(afterReconnect + 2);
});

// Each scope must stop its old HTTP cadence while push is live, then recover after a drop.
it.each([
  ["mine", 60_000, true],
  ["shared", 180_000, true],
  ["mine", 60_000, false],
  ["shared", 180_000, false],
] as const)(
  "uses %s polling at %i ms with reduced_ui_polling=%s",
  async (scope, interval, reducedPolling) => {
    const info = await resolveServerInfo();
    info.features.reduced_ui_polling = reducedPolling;
    const socket = await connect();
    const { result } = renderHook(() => useScopeCache(scope, interval), { wrapper });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(result.current.data?.pages[0].data.map((row) => row.id)).toEqual(["session"]);
    expect(requests).toHaveLength(1);
    if (!reducedPolling) {
      await advance(interval);
      expect(requests).toHaveLength(2);
      await advance(interval);
      expect(requests).toHaveLength(3);
      return;
    }
    await advance(interval);
    expect(requests).toHaveLength(1);
    await advance(300_000 - interval);
    expect(requests).toHaveLength(2);
    expect(requests.every((url) => url.searchParams.get("visibility") === scope)).toBe(true);
    await act(async () => {
      socket.close();
    });
    const beforeDrop = requests.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(interval);
    });
    expect(requests).toHaveLength(beforeDrop + 1);
    await act(async () => {
      BrowserSocket.latest.open();
    });
    await advance(interval);
    expect(requests).toHaveLength(beforeDrop + 1);
    await advance(300_000 - interval);
    expect(requests).toHaveLength(beforeDrop + 2);
    expect(result.current.data?.pages[0].data.map((row) => row.id)).toEqual(["session"]);
  },
);

// A live socket cannot repair denied HTTP access or an exhausted list-fetch retry.
it.each([
  ["mine", 60_000, 403, false],
  ["shared", 180_000, 503, false],
  ["mine", 60_000, 403, true],
  ["shared", 180_000, 503, true],
] as const)(
  "recovers %s at %i ms after HTTP %i (retained data: %s)",
  async (scope, interval, status, retained) => {
    await connect();
    listStatus = retained ? 200 : status;
    const { result } = renderHook(() => useScopeCache(scope, interval), { wrapper });
    await advance(100);
    if (retained) {
      expect(result.current.isSuccess).toBe(true);
      listStatus = status;
      await act(async () => {
        void result.current.refetch();
        await vi.advanceTimersByTimeAsync(100);
      });
      await advance(1);
    }
    expect(result.current.isError).toBe(true);
    const failedRequests = requests.length;
    listStatus = 200;
    await advance(interval + 1);
    expect(requests).toHaveLength(failedRequests + 1);
    expect(result.current.isSuccess).toBe(true);
    expect(result.current.data?.pages[0].data.map((row) => row.id)).toEqual(["session"]);
    // Recovery re-enables the floor instead of leaving a fast connected poll behind.
    await advance(interval);
    expect(requests).toHaveLength(failedRequests + 1);
    await advance(300_000 - interval);
    expect(requests).toHaveLength(failedRequests + 2);
  },
);

// Disabled polling must survive a connected socket and a successful initial fetch.
it.each([false, 0] as const)("keeps polling disabled with interval %s", async (interval) => {
  await connect();
  renderHook(() => useScopeCache("mine", interval), { wrapper });
  await advance(300_001);
  expect(requests).toHaveLength(1);
});

it.each([true, false])(
  "paces project reconciliation with reduced_ui_polling=%s and restores it after a drop",
  async (reducedPolling) => {
    const info = await resolveServerInfo();
    info.features.reduced_ui_polling = reducedPolling;
    const socket = await connect();
    const { result } = renderHook(() => useProjects(), { wrapper });
    await advance(1);
    expect(result.current.data).toEqual([{ id: "project", name: "Project" }]);
    expect(requests).toHaveLength(1);

    await advance(60_000);
    expect(requests).toHaveLength(reducedPolling ? 1 : 2);
    if (!reducedPolling) return;

    await advance(240_000);
    expect(requests).toHaveLength(2);
    await act(async () => {
      socket.close();
    });
    const beforeDrop = requests.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(requests).toHaveLength(beforeDrop + 1);
    await act(async () => {
      BrowserSocket.latest.open();
    });
    await advance(60_000);
    expect(requests).toHaveLength(beforeDrop + 1);
    await advance(240_000);
    expect(requests).toHaveLength(beforeDrop + 2);
  },
);

it("keeps project push invalidations immediate and recovers failed reads at the normal cadence", async () => {
  await connect();
  const { result } = renderHook(() => useProjects(), { wrapper });
  await advance(1);
  expect(requests).toHaveLength(1);

  await act(async () => {
    await client.invalidateQueries({ queryKey: ["projects"] });
  });
  expect(requests).toHaveLength(2);
  listStatus = 503;
  await act(async () => {
    await result.current.refetch();
  });
  await advance(1);
  expect(result.current.isError).toBe(true);
  const failedRequests = requests.length;
  listStatus = 200;
  await advance(60_001);
  expect(requests).toHaveLength(failedRequests + 1);
  expect(result.current.data).toEqual([{ id: "project", name: "Project" }]);
  expect(result.current.isSuccess).toBe(true);

  await advance(60_000);
  expect(requests).toHaveLength(failedRequests + 1);
  await advance(240_000);
  expect(requests).toHaveLength(failedRequests + 2);
});
