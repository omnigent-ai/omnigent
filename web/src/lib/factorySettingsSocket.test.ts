// The settings connection opts in on the project route, retries it, and stays stopped without one.
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as capabilities from "./capabilities";
import {
  factorySettingsSocket,
  SETTINGS_ENDED_CLOSE_CODE,
  setFactoryUpdatesProject,
} from "./sessionUpdatesSocket";
import { showFactoryProject, watchProjectSettings } from "./ticketActivityUpdates";

// A stand-in for the browser WebSocket: the test opens, closes and delivers frames by hand.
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

  receive(frame: unknown): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

function latestWs(): FakeWebSocket {
  const ws = FakeWebSocket.instances.at(-1);
  if (ws === undefined) throw new Error("no socket opened");
  return ws;
}

beforeEach(async () => {
  FakeWebSocket.instances = [];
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
  await capabilities.resolveServerInfo();
});

afterEach(() => {
  factorySettingsSocket.stop();
  setFactoryUpdatesProject(null);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("opts in on the project route, and stays stopped without one", () => {
  setFactoryUpdatesProject("project-one");
  factorySettingsSocket.start();
  const ws = latestWs();
  expect(new URL(ws.url).pathname).toBe("/v1/projects/project-one/factory/updates");
  ws.open();
  expect(ws.sent.at(-1)).toEqual({ type: "watch", session_ids: [], changes: ["settings"] });
  // Without a project route the settings socket never dials the root route.
  factorySettingsSocket.stop();
  setFactoryUpdatesProject(null);
  factorySettingsSocket.start();
  expect(FakeWebSocket.instances).toHaveLength(1);
  expect(factorySettingsSocket.routesToProject()).toBe(false);
});

it("keeps retrying the project route after failed opens and never dials the root route", () => {
  vi.useFakeTimers();
  setFactoryUpdatesProject("project-one");
  factorySettingsSocket.start();
  for (let attempt = 0; attempt < 4; attempt += 1) {
    const ws = latestWs();
    ws.onclose?.({ code: 1006, reason: "" } as CloseEvent);
    vi.advanceTimersByTime(10 * 60_000);
  }
  const retry = latestWs();
  expect(new URL(retry.url).pathname).toBe("/v1/projects/project-one/factory/updates");
  expect(
    FakeWebSocket.instances.some((ws) => new URL(ws.url).pathname === "/v1/factory/updates"),
  ).toBe(false);
  expect(factorySettingsSocket.routesToProject()).toBe(true);
});

it("stays stopped after the terminal close, and restarts when the project changes", () => {
  vi.useFakeTimers();
  const stopRoute = showFactoryProject("project-one");
  const unwatch = watchProjectSettings(() => {});
  const refused = latestWs();
  refused.open();
  refused.onclose?.({ code: SETTINGS_ENDED_CLOSE_CODE, reason: "" } as CloseEvent);
  vi.advanceTimersByTime(10 * 60_000);
  expect(FakeWebSocket.instances).toHaveLength(1);
  expect(factorySettingsSocket.isConnected()).toBe(false);
  const stopOther = showFactoryProject("project-two");
  expect(new URL(latestWs().url).pathname).toBe("/v1/projects/project-two/factory/updates");
  unwatch();
  stopOther();
  stopRoute();
});

it("restarts after the terminal close when a watcher for the same project mounts again", () => {
  vi.useFakeTimers();
  const stopRoute = showFactoryProject("project-one");
  const first = watchProjectSettings(() => {});
  const refused = latestWs();
  refused.open();
  refused.onclose?.({ code: SETTINGS_ENDED_CLOSE_CODE, reason: "" } as CloseEvent);
  first();
  const second = watchProjectSettings(() => {});
  expect(FakeWebSocket.instances).toHaveLength(2);
  expect(new URL(latestWs().url).pathname).toBe("/v1/projects/project-one/factory/updates");
  second();
  stopRoute();
});

async function expectNoSettingsConnection(advertised: boolean | undefined): Promise<void> {
  vi.resetModules();
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response(
        JSON.stringify({
          features: { factory: true },
          ticket_activity_push: true,
          factory_project_updates: true,
          ...(advertised === undefined ? {} : { factory_project_settings_changes: advertised }),
        }),
      ),
  );
  const freshCapabilities = await import("./capabilities");
  await freshCapabilities.resolveServerInfo();
  const ticketActivity = await import("./ticketActivityUpdates");
  const stopRoute = ticketActivity.showFactoryProject("project-one");
  const unwatch = ticketActivity.watchProjectSettings(() => {});
  expect(FakeWebSocket.instances).toHaveLength(0);
  unwatch();
  stopRoute();
}

// An older server, and one that answers the capability false, both keep the board's poll.
it("opens no settings connection when the server does not advertise the capability", async () => {
  await expectNoSettingsConnection(undefined);
  await expectNoSettingsConnection(false);
});
