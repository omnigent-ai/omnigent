// Guards the renderer's reads of the session's device binding, and which desktop shells count
// as able to show this Mac's Chrome. The server route and the desktop global are the fakes.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import { macChromeViewerBridge, readSessionBinding, sessionBinding } from "./macChrome";

const BINDING_URL = "/v1/sessions/conv_1/resources/chrome_browser/desktop";
let network = settingsRouteTable([]);

beforeEach(() => {
  network = settingsRouteTable([]);
  vi.stubGlobal("fetch", network.fetch);
});
afterEach(() => vi.unstubAllGlobals());

describe("readSessionBinding", () => {
  it("tells bound, unbound, refused and a failed read apart", async () => {
    const cases: [unknown, number, unknown, unknown][] = [
      [{ device_id: "mac-a" }, 200, { kind: "bound", deviceId: "mac-a" }, "mac-a"],
      [{ device_id: null }, 200, { kind: "unbound" }, null],
      [{ error: { code: "forbidden" } }, 403, { kind: "refused" }, undefined],
      [{ detail: "Not Found" }, 404, { kind: "refused" }, undefined],
      [{ detail: "boom" }, 503, { kind: "error" }, undefined],
      [{ device_id: 7 }, 200, { kind: "error" }, undefined],
    ];
    for (const [body, status, read, legacy] of cases) {
      network.set({ url: BINDING_URL, body, status });
      // oxlint-disable-next-line no-await-in-loop -- one server answer at a time
      expect(await readSessionBinding("conv_1")).toEqual(read);
      // oxlint-disable-next-line no-await-in-loop -- B2's reader keeps its own answers
      expect(await sessionBinding("conv_1")).toEqual(legacy);
    }
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.reject(new TypeError("offline"))),
    );
    expect(await readSessionBinding("conv_1")).toEqual({ kind: "error" });
  });
});

describe("macChromeViewerBridge", () => {
  const agentPart = { version: 1, deviceId: vi.fn(), consent: vi.fn(), agent: vi.fn() };

  it("is the bridge only on a shell with the viewer part, so the tab keeps the host's view", () => {
    const full = { ...agentPart, attachViewer: vi.fn() };
    const shells: [unknown, unknown][] = [
      [{ kind: "electron", macChrome: agentPart }, null],
      [{ kind: "electron", macChrome: full }, full],
      [undefined, null],
    ];
    for (const [desktop, bridge] of shells) {
      vi.stubGlobal("omnigentDesktop", desktop);
      expect(macChromeViewerBridge()).toBe(bridge);
    }
  });
});
