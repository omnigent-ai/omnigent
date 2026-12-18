import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bindSession, macChromeDeviceId } from "@/lib/macChrome";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import { chooseMacChrome, readSessionBinding, takeOverOnThisMac } from "./macChromeChoice";
import type { MacChromeViewerBridge } from "./macChromeLocalSocket";

vi.mock("@/lib/macChrome", () => ({
  bindSession: vi.fn(async () => true),
  macChromeDeviceId: vi.fn(),
}));

const BRIDGE = { version: 1 } as MacChromeViewerBridge;
const THIS_MAC = "mac-this";
const BINDING_URL = "/v1/sessions/conv_1/resources/chrome_browser/desktop";

let network = settingsRouteTable([]);
/** The server's answer to the owner's binding read. */
function binding(body: unknown, status = 200) {
  network.set({ url: BINDING_URL, body, status });
}

beforeEach(() => {
  network = settingsRouteTable([]);
  vi.stubGlobal("fetch", network.fetch);
  vi.mocked(bindSession).mockClear();
  vi.mocked(macChromeDeviceId).mockResolvedValue(THIS_MAC);
});
afterEach(() => vi.unstubAllGlobals());

const choose = (overrides: Partial<Parameters<typeof chooseMacChrome>[0]> = {}) =>
  chooseMacChrome({
    sessionId: "conv_1",
    bridge: BRIDGE,
    readOnly: false,
    hostReason: "not-configured",
    ...overrides,
  });

describe("readSessionBinding", () => {
  it("tells a refusal from a failed read", async () => {
    binding({ device_id: "mac-a" });
    expect(await readSessionBinding("conv_1")).toBe("mac-a");
    binding({ device_id: null });
    expect(await readSessionBinding("conv_1")).toBeNull();
    binding({ error: { code: "forbidden" } }, 403);
    expect(await readSessionBinding("conv_1")).toBe("refused");
    binding({ detail: "Not Found" }, 404);
    expect(await readSessionBinding("conv_1")).toBe("refused");
    binding({ detail: "boom" }, 503);
    expect(await readSessionBinding("conv_1")).toBe("error");
  });
});

describe("chooseMacChrome", () => {
  it("shows this Mac's Chrome for an unbound session, and binds it here", async () => {
    binding({ device_id: null });
    expect(await choose()).toEqual({ kind: "mac" });
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
  });

  it("asks again when binding the session here fails, rather than show an unbound Chrome", async () => {
    binding({ device_id: null });
    vi.mocked(bindSession).mockResolvedValueOnce(false);
    expect(await choose()).toEqual({ kind: "retry" });
  });

  it("shows this Mac's Chrome for a session bound here, without binding again", async () => {
    binding({ device_id: THIS_MAC });
    expect(await choose()).toEqual({ kind: "mac" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("says another Mac has it, and offers to move it here", async () => {
    binding({ device_id: "mac-other" });
    expect(await choose()).toEqual({ kind: "elsewhere", canTakeOver: true });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("never shows this Mac's Chrome to someone who isn't the owner", async () => {
    binding({ error: { code: "forbidden" } }, 403);
    expect(await choose()).toEqual({ kind: "none" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("never shows it on a server that can't bind sessions", async () => {
    binding({ detail: "Not Found" }, 404);
    expect(await choose()).toEqual({ kind: "none" });
  });

  it("asks again, rather than guessing, when the binding can't be read", async () => {
    binding({ detail: "boom" }, 503);
    expect(await choose()).toEqual({ kind: "retry" });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.reject(new TypeError("offline"))),
    );
    expect(await choose()).toEqual({ kind: "retry" });
  });

  it("keeps an offline runner's session here only when it was already here", async () => {
    binding({ device_id: THIS_MAC });
    expect(await choose({ hostReason: "offline" })).toEqual({ kind: "mac" });
    binding({ device_id: null });
    expect(await choose({ hostReason: "offline" })).toEqual({ kind: "none" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("points a plain browser or a view-only pane to the Mac", async () => {
    binding({ device_id: "mac-other" });
    expect(await choose({ bridge: null })).toEqual({ kind: "elsewhere", canTakeOver: false });
    expect(await choose({ readOnly: true })).toEqual({ kind: "elsewhere", canTakeOver: false });
    binding({ error: { code: "forbidden" } }, 403);
    expect(await choose({ bridge: null })).toEqual({ kind: "none" });
  });

  it("doesn't send a desktop that runs the session but can't show it to another Mac", async () => {
    binding({ device_id: THIS_MAC });
    expect(await choose({ bridge: null })).toEqual({ kind: "none" });
  });

  it("moves the session here on request", async () => {
    expect(await takeOverOnThisMac("conv_1")).toBe(true);
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
    vi.mocked(macChromeDeviceId).mockResolvedValue(null);
    expect(await takeOverOnThisMac("conv_1")).toBe(false);
  });
});
