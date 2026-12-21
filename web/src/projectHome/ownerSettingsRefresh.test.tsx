// An owner's board shows the settings the server stores: a pushed change or a reconnect re-reads them, and the timed re-read runs only while the push channel is not live or the last read failed.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as capabilities from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { factoryKeys } from "@/lib/factoryApi";
import { factorySettingsSocket } from "@/lib/sessionUpdatesSocket";
import { showFactoryProject } from "@/lib/ticketActivityUpdates";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { useOwnerSettingsPush } from "./useTicketActivityPush";

const PROJECT = "project-one";
const SETTINGS_PATH = `/v1/projects/${PROJECT}/factory`;

// The browser WebSocket stand-in: the test opens it, drops it, and sends frames by hand.
class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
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
    this.readyState = FakeWebSocket.CLOSED;
  }

  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  acknowledge(changes?: string[]): void {
    const snapshot = { type: "snapshot", items: [], ...(changes ? { changes } : {}) };
    this.onmessage?.({ data: JSON.stringify(snapshot) });
  }

  pushSettingsChanged(): void {
    const frame = { type: "settings_changed", project_id: PROJECT };
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  drop(): void {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code: 1006, reason: "" } as CloseEvent);
  }
}

const latestWs = (): FakeWebSocket => {
  const ws = FakeWebSocket.instances.at(-1);
  if (ws === undefined) throw new Error("no socket opened");
  return ws;
};

// The server's stored settings, and the HTTP answer the settings read gets.
let mandate = "first";
let settingsStatus = 200;
let settingsReads = 0;

const SERVER_INFO = {
  features: { factory: true },
  ticket_activity_push: true,
  factory_project_updates: true,
  factory_project_settings_changes: true,
};

function OwnerBoard() {
  useOwnerSettingsPush(PROJECT, true);
  const settings = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: async () => {
      const response = await fetch(SETTINGS_PATH);
      if (!response.ok) throw new Error(`settings ${response.status}`);
      return (await response.json()) as { mandate: string };
    },
    retry: false,
  });
  return <p data-testid="mandate">{settings.data?.mandate ?? "loading"}</p>;
}

function renderBoard(client: QueryClient, info: capabilities.ServerInfo) {
  return render(
    <CapabilitiesProvider info={info}>
      <QueryClientProvider client={client}>
        <CardStatusProvider projectId={PROJECT} enabled visible refreshSettings watchSettings>
          <OwnerBoard />
        </CardStatusProvider>
      </QueryClientProvider>
    </CapabilitiesProvider>,
  );
}

const liveNow = () => factorySettingsSocket.acceptsChanges("settings");

let stopRoute: () => void = () => {};
let info: capabilities.ServerInfo;

beforeEach(async () => {
  FakeWebSocket.instances = [];
  mandate = "first";
  settingsStatus = 200;
  settingsReads = 0;
  // The card's clock skips hidden pages, and jsdom does not report a visible page by default.
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === SETTINGS_PATH) {
        settingsReads += 1;
        return settingsStatus === 200
          ? new Response(JSON.stringify({ mandate }))
          : new Response("{}", { status: settingsStatus });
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

// RTL's waitFor polls with setInterval, which some cases fake; this flushes real timers instead.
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

async function connectAndAcknowledge(changes?: string[]): Promise<void> {
  await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0));
  act(() => {
    latestWs().open();
    latestWs().acknowledge(changes);
  });
}

describe("owner board settings refresh", () => {
  it("shows a setting the server changed, once the connection pushes settings_changed", async () => {
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await connectAndAcknowledge(["settings"]);
    expect(liveNow()).toBe(true);
    mandate = "second";
    act(() => latestWs().pushSettingsChanged());
    await until(() => screen.getByTestId("mandate").textContent === "second");
  });

  it("shows the stored setting again after a reconnect, when the acknowledgment is in", async () => {
    const client = new QueryClient();
    renderBoard(client, info);
    await connectAndAcknowledge(["settings"]);
    act(() => latestWs().drop());
    expect(liveNow()).toBe(false);
    mandate = "changed while disconnected";
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2), { timeout: 10_000 });
    act(() => {
      latestWs().open();
      latestWs().acknowledge(["settings"]);
    });
    await until(() => screen.getByTestId("mandate").textContent === "changed while disconnected");
    expect(liveNow()).toBe(true);
  });

  it("keeps the timed re-read when the acknowledgment has no settings change", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await connectAndAcknowledge();
    expect(liveNow()).toBe(false);
    refetch.mockClear();
    // The card's clock asks for the settings on its own schedule; the read itself is covered by the failure case below.
    act(() => vi.advanceTimersByTime(31_000));
    expect(refetch).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: factoryKeys.settings(PROJECT) }),
      expect.anything(),
    );
  });

  it("stops the timed re-read while the acknowledged connection is live", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await connectAndAcknowledge(["settings"]);
    expect(liveNow()).toBe(true);
    const before = settingsReads;
    act(() => vi.advanceTimersByTime(62_000));
    expect(settingsReads).toBe(before);
  });

  it("keeps the timed re-read until a settings read succeeds again after a failure", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    const client = new QueryClient();
    renderBoard(client, info);
    await until(() => screen.getByTestId("mandate").textContent === "first");
    await connectAndAcknowledge(["settings"]);
    expect(liveNow()).toBe(true);
    settingsStatus = 500;
    act(() => latestWs().pushSettingsChanged());
    await until(() => client.getQueryState(factoryKeys.settings(PROJECT))?.status === "error");
    expect(liveNow()).toBe(true);
    const failedAt = settingsReads;
    // The socket still acknowledges, but the failed read keeps the timed re-read on.
    mandate = "recovered";
    settingsStatus = 200;
    act(() => vi.advanceTimersByTime(31_000));
    await until(() => screen.getByTestId("mandate").textContent === "recovered");
    expect(settingsReads).toBeGreaterThan(failedAt);
    const stoppedAt = settingsReads;
    act(() => vi.advanceTimersByTime(62_000));
    expect(settingsReads).toBe(stoppedAt);
  });
});
