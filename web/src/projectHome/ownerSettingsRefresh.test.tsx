// An owner's board re-reads settings on a pushed change and on each reconnect, and polls only while the connection does not acknowledge settings.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as capabilities from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { factorySettingsSocket } from "@/lib/sessionUpdatesSocket";
import { showFactoryProject } from "@/lib/ticketActivityUpdates";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { useOwnerSettingsPush } from "./useTicketActivityPush";

const PROJECT = "project-one";

// The browser WebSocket stand-in: the test opens it, closes it, and sends frames by hand.
class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  sent: Record<string, unknown>[] = [];
  url: string;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(JSON.parse(data) as Record<string, unknown>);
  }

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

// The board's settings query: each read returns the next mandate, so a refresh is visible.
let reads = 0;

function OwnerBoard({ enabled }: { enabled: boolean }) {
  const live = useOwnerSettingsPush(PROJECT, enabled);
  const settings = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: async () => ({ mandate: `mandate ${++reads}` }),
  });
  return (
    <>
      <p data-testid="live">{String(live)}</p>
      <p data-testid="mandate">{settings.data?.mandate ?? "loading"}</p>
    </>
  );
}

let serverInfo: capabilities.ServerInfo = { features: {} } as capabilities.ServerInfo;

function renderBoard(client: QueryClient) {
  return render(
    <CapabilitiesProvider info={serverInfo}>
      <QueryClientProvider client={client}>
        <CardStatusProvider projectId={PROJECT} enabled visible refreshSettings watchSettings>
          <OwnerBoard enabled />
        </CardStatusProvider>
      </QueryClientProvider>
    </CapabilitiesProvider>,
  );
}

let stopRoute: () => void = () => {};

beforeEach(async () => {
  FakeWebSocket.instances = [];
  reads = 0;
  // The card's clock skips hidden pages, and jsdom does not report a visible page by default.
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response(
        JSON.stringify({
          features: { factory: true },
          ticket_activity_push: true,
          factory_project_updates: true,
          factory_project_settings_changes: true,
        }),
      ),
  );
  vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  serverInfo = await capabilities.resolveServerInfo();
  stopRoute = showFactoryProject(PROJECT);
});

afterEach(() => {
  cleanup();
  stopRoute();
  factorySettingsSocket.stop();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("owner board settings refresh", () => {
  it("re-reads settings when the owner's connection pushes settings_changed", async () => {
    const client = new QueryClient();
    renderBoard(client);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    act(() => {
      latestWs().open();
      latestWs().acknowledge(["settings"]);
    });
    await waitFor(() => expect(screen.getByTestId("live").textContent).toBe("true"));
    await waitFor(() => expect(screen.getByTestId("mandate").textContent).not.toBe("loading"));
    const before = reads;
    act(() => latestWs().pushSettingsChanged());
    await waitFor(() => expect(reads).toBeGreaterThan(before));
  });

  it("re-reads once on each reconnect's acknowledgment and reports live again", async () => {
    const client = new QueryClient();
    renderBoard(client);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    act(() => {
      latestWs().open();
      latestWs().acknowledge(["settings"]);
    });
    await waitFor(() => expect(screen.getByTestId("live").textContent).toBe("true"));
    act(() => latestWs().drop());
    expect(screen.getByTestId("live").textContent).toBe("false");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2), { timeout: 10_000 });
    const before = reads;
    act(() => {
      latestWs().open();
      latestWs().acknowledge(["settings"]);
    });
    await waitFor(() => expect(reads).toBeGreaterThan(before));
    expect(screen.getByTestId("live").textContent).toBe("true");
  });

  it("keeps the poll when the connection's acknowledgment has no settings change", async () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    renderBoard(client);
    act(() => {
      latestWs().open();
      latestWs().acknowledge();
    });
    expect(screen.getByTestId("live").textContent).toBe("false");
    refetch.mockClear();
    act(() => vi.advanceTimersByTime(31_000));
    expect(refetch).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: factoryKeys.settings(PROJECT) }),
      expect.anything(),
    );
  });

  it("stops the poll while the acknowledged connection is live", async () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    renderBoard(client);
    act(() => {
      latestWs().open();
      latestWs().acknowledge(["settings"]);
    });
    expect(screen.getByTestId("live").textContent).toBe("true");
    const refetch = vi.spyOn(client, "refetchQueries");
    act(() => vi.advanceTimersByTime(62_000));
    expect(refetch).not.toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: factoryKeys.settings(PROJECT) }),
      expect.anything(),
    );
  });
});
