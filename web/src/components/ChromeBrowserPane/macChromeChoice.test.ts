// Guards which Chrome the tab shows once the session's host has none: this Mac's (bound here
// first), another Mac's, or none, failing closed. The binding route and the desktop bridge are
// the fakes; the binding reads and writes are the real ones.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MacChromeViewerBridge, SessionBindingRead } from "@/lib/macChrome";
import {
  chooseMacChrome,
  decideMacChrome,
  type MacChromeFacts,
  takeOverOnThisMac,
} from "./macChromeChoice";

const THIS_MAC = "mac-this";
const BINDING = "/v1/sessions/conv_1/resources/chrome_browser/desktop";
const bound = (deviceId: string): SessionBindingRead => ({ kind: "bound", deviceId });
const UNBOUND: SessionBindingRead = { kind: "unbound" };
const NOT_INSTALLED = { ok: false, reason: "chrome_not_installed" };

describe("decideMacChrome", () => {
  it("shows this Mac's Chrome only to a pane that can, failing closed otherwise", () => {
    const rows: [Partial<MacChromeFacts>, ReturnType<typeof decideMacChrome>][] = [
      // Unbound: bound here first; without its own id this desktop can't be bound.
      [{}, { kind: "mac", bind: true }],
      [{ device: null }, { kind: "retry" }],
      // Already bound here: no second write.
      [{ binding: bound(THIS_MAC) }, { kind: "mac", bind: false }],
      // A failed read asks again rather than guessing; a refusal shows nothing.
      [{ binding: { kind: "error" } }, { kind: "retry" }],
      [{ binding: { kind: "refused" } }, { kind: "none" }],
      [{ binding: { kind: "refused" }, canShow: false }, { kind: "none" }],
      // This Mac can't run Chrome: say so, bind nothing; a shell too old to say is believed.
      [{ available: NOT_INSTALLED }, { kind: "unavailable", reason: "chrome_not_installed" }],
      [{ available: null }, { kind: "mac", bind: true }],
      // Another Mac has it: offer to move it only to a Mac that can run Chrome.
      [{ binding: bound("mac-other") }, { kind: "elsewhere", canTakeOver: true }],
      [
        { binding: bound("mac-other"), available: NOT_INSTALLED },
        { kind: "elsewhere", canTakeOver: false },
      ],
      // A plain browser or view-only pane points to the Mac, but not to one that runs it.
      [
        { canShow: false, binding: bound("mac-other") },
        { kind: "elsewhere", canTakeOver: false },
      ],
      [{ canShow: false, binding: bound(THIS_MAC) }, { kind: "none" }],
      [{ canShow: false, binding: UNBOUND }, { kind: "none" }],
      [{ canShow: false, binding: { kind: "error" } }, { kind: "none" }],
    ];
    for (const [facts, choice] of rows) {
      const decided = decideMacChrome({
        binding: UNBOUND,
        canShow: true,
        device: THIS_MAC,
        available: { ok: true },
        ...facts,
      });
      expect(decided, JSON.stringify(facts)).toEqual(choice);
    }
  });
});

/** The binding route: GET answers the session's device; PUT binds, unless told to fail. */
function bindingServer() {
  const server = {
    device: null as string | null,
    putStatus: 200,
    puts: [] as (string | null)[],
    /** Runs as a PUT arrives, before it applies: another Mac binding meanwhile, say. */
    beforePut: null as (() => void) | null,
    /** A server from before the conditional bind: its route answers 404. */
    oldServer: false,
  };
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : null;
    const url = new URL(request?.url ?? String(input), window.location.href);
    const method = init?.method ?? request?.method ?? "GET";
    const conditional = url.pathname === `${BINDING}/bind_if_unbound`;
    if (url.pathname !== BINDING && !conditional) return new Response("{}", { status: 404 });
    if (conditional && server.oldServer) return new Response("{}", { status: 404 });
    if (method === "PUT" || conditional) {
      const body = init?.body ?? (request ? await request.text() : "{}");
      const { device_id: device } = JSON.parse(String(body)) as { device_id: string | null };
      server.puts.push(device);
      server.beforePut?.();
      if (server.putStatus !== 200) return new Response("{}", { status: server.putStatus });
      if (conditional && server.device !== null && server.device !== device) {
        return new Response("{}", { status: 409 });
      }
      server.device = device;
      return new Response(JSON.stringify({ device_id: device, generation: "g1" }), {
        status: 200,
      });
    }
    return new Response(JSON.stringify({ device_id: server.device }), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);
  return server;
}

function desktop(available: { ok: boolean; reason?: string } = { ok: true }) {
  const bridge = {
    version: 1,
    deviceId: vi.fn(async () => THIS_MAC),
    consent: vi.fn(),
    agent: vi.fn(),
    attachViewer: vi.fn(),
    available: vi.fn(async () => available),
  } as unknown as MacChromeViewerBridge;
  // The device id is read through the desktop global, as the app reads it.
  vi.stubGlobal("omnigentDesktop", { kind: "electron", macChrome: bridge });
  return bridge;
}

describe("chooseMacChrome", () => {
  let server = bindingServer();
  beforeEach(() => {
    server = bindingServer();
  });
  afterEach(() => vi.unstubAllGlobals());

  it("binds an unbound session here before showing it, and asks again when that fails", async () => {
    const bridge = desktop();
    server.putStatus = 503;
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "retry",
    });
    expect(server.device).toBeNull();
    server.putStatus = 200;
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "mac",
      bind: true,
    });
    expect(server.device).toBe(THIS_MAC);
  });

  it("doesn't take a session another Mac bound after the pane read it unbound", async () => {
    const bridge = desktop();
    server.beforePut = () => {
      server.device = "mac-other";
    };
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "retry",
    });
    expect(server.device).toBe("mac-other");
    server.beforePut = null;
    // Read again, it shows that Mac's card.
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "elsewhere",
      canTakeOver: true,
    });
  });

  it("binds as before on a server without the conditional bind", async () => {
    const bridge = desktop();
    server.oldServer = true;
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "mac",
      bind: true,
    });
    expect(server.device).toBe(THIS_MAC);
  });

  it("checks this Mac can run Chrome before binding", async () => {
    const bridge = desktop(NOT_INSTALLED);
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "unavailable",
      reason: "chrome_not_installed",
    });
    expect(server.puts).toEqual([]);
  });

  it("moves the session here on the user's request", async () => {
    desktop();
    server.device = "mac-other";
    expect(await takeOverOnThisMac("conv_1")).toBe(true);
    expect(server.puts).toEqual([THIS_MAC]);
    expect(server.device).toBe(THIS_MAC);
  });
});
