import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as capabilities from "./capabilities";
import {
  factorySettingsSocket,
  setFactoryUpdatesProject,
  SessionUpdatesSocket,
} from "./sessionUpdatesSocket";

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

it("opts in to settings on the project route", () => {
  setFactoryUpdatesProject("project-one");
  factorySettingsSocket.start();
  const ws = latestWs();
  expect(new URL(ws.url).pathname).toBe("/v1/projects/project-one/factory/updates");
  ws.open();
  expect(ws.sent.at(-1)).toEqual({ type: "watch", session_ids: [], changes: ["settings"] });
});

it("never sends the settings opt-in on the root route", () => {
  setFactoryUpdatesProject(null);
  const root = new SessionUpdatesSocket("/v1/factory/updates");
  root.start();
  const ws = latestWs();
  expect(new URL(ws.url).pathname).toBe("/v1/factory/updates");
  ws.open();
  expect(ws.sent.at(-1)).toEqual({ type: "watch", session_ids: [] });
  root.stop();
});

it("delivers settings_changed frames to subscribers", () => {
  setFactoryUpdatesProject("project-one");
  factorySettingsSocket.start();
  const ws = latestWs();
  ws.open();
  const frames: unknown[] = [];
  const unsubscribe = factorySettingsSocket.subscribe((frame) => frames.push(frame));
  ws.receive({ type: "settings_changed", project_id: "project-one" });
  expect(frames).toContainEqual({ type: "settings_changed", project_id: "project-one" });
  unsubscribe();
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

it("stays stopped without a project route", () => {
  setFactoryUpdatesProject(null);
  factorySettingsSocket.start();
  expect(FakeWebSocket.instances).toHaveLength(0);
  expect(factorySettingsSocket.isConnected()).toBe(false);
  expect(factorySettingsSocket.routesToProject()).toBe(false);
});
