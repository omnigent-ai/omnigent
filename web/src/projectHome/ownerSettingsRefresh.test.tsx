// An owner's board re-reads its settings when the server pushes a change made on this server, and its timed re-read keeps running alongside the connection.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as capabilities from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { factoryKeys, getFactorySettings } from "@/lib/factoryApi";
import { factorySettingsSocket } from "@/lib/sessionUpdatesSocket";
import { showFactoryProject } from "@/lib/ticketActivityUpdates";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { useFactoryUpdatesProject, useOwnerSettingsPush } from "./useTicketActivityPush";

const PROJECT = "project-one";
const SETTINGS_PATH = `/v1/projects/${PROJECT}/factory`;

// The browser WebSocket stand-in: the test opens it and sends frames by hand.
class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  closeCount = 0;
  url: string;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(): void {}

  close(): void {
    this.closeCount += 1;
    this.readyState = FakeWebSocket.CLOSED;
  }

  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  drop(): void {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code: 1011, reason: "" } as CloseEvent);
  }

  acknowledge(): void {
    this.onmessage?.({ data: JSON.stringify({ type: "snapshot", items: [] }) });
  }

  pushSettingsChanged(): void {
    const frame = { type: "settings_changed", project_id: PROJECT };
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

const latestWs = (): FakeWebSocket => {
  const ws = FakeWebSocket.instances.at(-1);
  if (ws === undefined) throw new Error("no socket opened");
  return ws;
};

// The server's stored settings, and the HTTP answer the settings read gets.
let mandate = "first";

const SERVER_INFO = {
  features: { factory: true },
  ticket_activity_push: true,
  factory_project_updates: true,
  factory_project_settings_changes: true,
};

// The board's settings query, through the production reader.
function Settings() {
  const settings = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: () => getFactorySettings(PROJECT),
    retry: false,
  });
  return <p data-testid="mandate">{settings.data?.mandate ?? "loading"}</p>;
}

function renderBoard(client: QueryClient, info: capabilities.ServerInfo) {
  return render(
    <CapabilitiesProvider info={info}>
      <QueryClientProvider client={client}>
        <CardStatusProvider projectId={PROJECT} enabled visible refreshSettings watchSettings>
          <Settings />
        </CardStatusProvider>
      </QueryClientProvider>
    </CapabilitiesProvider>,
  );
}

let stopRoute: () => void = () => {};
let info: capabilities.ServerInfo;

beforeEach(async () => {
  FakeWebSocket.instances = [];
  mandate = "first";
  // The card's clock skips hidden pages, and jsdom does not report a visible page by default.
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === SETTINGS_PATH) {
        return new Response(JSON.stringify({ mandate }));
      }
      return new Response(JSON.stringify(SERVER_INFO));
    }),
  );
  vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  info = await capabilities.resolveServerInfo();
  stopRoute = showFactoryProject(PROJECT);
});

afterEach(() => {
  cleanup();
  stopRoute();
  factorySettingsSocket.stop();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// RTL's waitFor polls with setInterval, which the timed-re-read case fakes; this flushes real timers instead.
function nextTick(): Promise<void> {
  return act(async () => {
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 10);
    });
  });
}

async function until(check: () => boolean, attempts = 200): Promise<void> {
  if (check() || attempts === 0) {
    expect(check()).toBe(true);
    return;
  }
  await nextTick();
  return until(check, attempts - 1);
}

describe("owner board settings refresh", () => {
  it("keeps the settings socket open across tab visibility changes with board push off", async () => {
    stopRoute();
    function OwnerBoard() {
      useFactoryUpdatesProject(PROJECT);
      useOwnerSettingsPush(PROJECT, true);
      return null;
    }
    render(
      <CapabilitiesProvider
        info={{ ...info, features: { ...info.features, factory_board_push: false } }}
      >
        <QueryClientProvider client={new QueryClient()}>
          <OwnerBoard />
        </QueryClientProvider>
      </CapabilitiesProvider>,
    );
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const socket = latestWs();
    act(() => socket.open());
    const visibility = vi.spyOn(document, "visibilityState", "get");
    act(() => {
      visibility.mockReturnValue("hidden");
      document.dispatchEvent(new Event("visibilitychange"));
    });
    act(() => {
      visibility.mockReturnValue("visible");
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(FakeWebSocket.instances).toEqual([socket]);
    expect(latestWs()).toBe(socket);
    expect(socket.readyState).toBe(FakeWebSocket.OPEN);
    expect(socket.closeCount).toBe(0);
  });

  it("re-reads the stored setting through the real query when settings_changed arrives", async () => {
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0));
    act(() => latestWs().open());
    mandate = "second";
    act(() => latestWs().pushSettingsChanged());
    await until(() => screen.getByTestId("mandate").textContent === "second");
  });

  it("re-reads on reopen, so a change missed while a 1011 reconnect was in flight shows up", async () => {
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0));
    act(() => {
      latestWs().open();
      latestWs().acknowledge();
    });
    // The connection drops and the change lands before the client reconnects.
    act(() => latestWs().drop());
    mandate = "changed while disconnected";
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2), { timeout: 10_000 });
    act(() => {
      latestWs().open();
      latestWs().acknowledge();
    });
    await until(() => screen.getByTestId("mandate").textContent === "changed while disconnected");
  });

  it("keeps the timed re-read running while the connection is open", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"], shouldAdvanceTime: true });
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    act(() => latestWs().open());
    mandate = "re-read on the clock";
    act(() => vi.advanceTimersByTime(31_000));
    await until(() => screen.getByTestId("mandate").textContent === "re-read on the clock");
  });
});
