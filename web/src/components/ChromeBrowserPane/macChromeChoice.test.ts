import { beforeEach, describe, expect, it, vi } from "vitest";
import { bindSession, macChromeDeviceId, sessionBinding } from "@/lib/macChrome";
import { chooseMacChrome, takeOverOnThisMac } from "./macChromeChoice";
import type { MacChromeViewerBridge } from "./macChromeLocalSocket";

vi.mock("@/lib/macChrome", () => ({
  sessionBinding: vi.fn(),
  bindSession: vi.fn(async () => true),
  macChromeDeviceId: vi.fn(),
}));

const BRIDGE = { version: 1 } as MacChromeViewerBridge;
const THIS_MAC = "mac-this";

beforeEach(() => {
  vi.mocked(sessionBinding).mockReset();
  vi.mocked(bindSession).mockClear();
  vi.mocked(macChromeDeviceId).mockResolvedValue(THIS_MAC);
});

const choose = (overrides: Partial<Parameters<typeof chooseMacChrome>[0]> = {}) =>
  chooseMacChrome({
    sessionId: "conv_1",
    bridge: BRIDGE,
    readOnly: false,
    hostReason: "not-configured",
    ...overrides,
  });

describe("chooseMacChrome", () => {
  it("shows this Mac's Chrome for an unbound session, and binds it here", async () => {
    vi.mocked(sessionBinding).mockResolvedValue(null);
    expect(await choose()).toEqual({ kind: "mac" });
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
  });

  it("shows this Mac's Chrome for a session bound here, without binding again", async () => {
    vi.mocked(sessionBinding).mockResolvedValue(THIS_MAC);
    expect(await choose()).toEqual({ kind: "mac" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("says another Mac has it, and offers to move it here", async () => {
    vi.mocked(sessionBinding).mockResolvedValue("mac-other");
    expect(await choose()).toEqual({ kind: "elsewhere", canTakeOver: true });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("shows this Mac's Chrome on a server that can't bind sessions", async () => {
    vi.mocked(sessionBinding).mockResolvedValue(undefined);
    expect(await choose()).toEqual({ kind: "mac" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("keeps an offline runner's session here only when it was already here", async () => {
    vi.mocked(sessionBinding).mockResolvedValue(THIS_MAC);
    expect(await choose({ hostReason: "offline" })).toEqual({ kind: "mac" });
    vi.mocked(sessionBinding).mockResolvedValue(null);
    expect(await choose({ hostReason: "offline" })).toEqual({ kind: "none" });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("points a plain browser or a view-only pane to the Mac", async () => {
    vi.mocked(sessionBinding).mockResolvedValue("mac-other");
    expect(await choose({ bridge: null })).toEqual({ kind: "elsewhere", canTakeOver: false });
    expect(await choose({ readOnly: true })).toEqual({ kind: "elsewhere", canTakeOver: false });
    vi.mocked(sessionBinding).mockResolvedValue(undefined);
    expect(await choose({ bridge: null })).toEqual({ kind: "none" });
  });

  it("moves the session here on request", async () => {
    expect(await takeOverOnThisMac("conv_1")).toBe(true);
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
    vi.mocked(macChromeDeviceId).mockResolvedValue(null);
    expect(await takeOverOnThisMac("conv_1")).toBe(false);
  });
});
