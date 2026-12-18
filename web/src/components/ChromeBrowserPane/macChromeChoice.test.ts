import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  bindSession,
  macChromeDeviceId,
  type MacChromeViewerBridge,
  readSessionBinding,
  type SessionBindingRead,
} from "@/lib/macChrome";
import {
  chooseMacChrome,
  decideMacChrome,
  type MacChromeFacts,
  takeOverOnThisMac,
} from "./macChromeChoice";

vi.mock("@/lib/macChrome", () => ({
  bindSession: vi.fn(async () => true),
  macChromeDeviceId: vi.fn(),
  readSessionBinding: vi.fn(),
}));

const THIS_MAC = "mac-this";
const bound = (deviceId: string): SessionBindingRead => ({ kind: "bound", deviceId });
const UNBOUND: SessionBindingRead = { kind: "unbound" };
const NOT_INSTALLED = { ok: false, reason: "chrome_not_installed" };

const decide = (facts: Partial<MacChromeFacts>) =>
  decideMacChrome({
    binding: UNBOUND,
    canShow: true,
    device: THIS_MAC,
    available: { ok: true },
    ...facts,
  });

describe("decideMacChrome", () => {
  it("shows this Mac's Chrome for an unbound session, binding it here", () => {
    expect(decide({})).toEqual({ kind: "mac", bind: true });
    // Without its own id this desktop can't be bound, so the agent would never reach it.
    expect(decide({ device: null })).toEqual({ kind: "retry" });
  });

  it("shows this Mac's Chrome for a session already bound here", () => {
    expect(decide({ binding: bound(THIS_MAC) })).toEqual({ kind: "mac", bind: false });
  });

  it("says another Mac has it, offering to move it only to a Mac that can run Chrome", () => {
    expect(decide({ binding: bound("mac-other") })).toEqual({
      kind: "elsewhere",
      canTakeOver: true,
    });
    expect(decide({ binding: bound("mac-other"), available: NOT_INSTALLED })).toEqual({
      kind: "elsewhere",
      canTakeOver: false,
    });
  });

  it("says so, without binding, on a Mac that can't run Chrome", () => {
    expect(decide({ available: NOT_INSTALLED })).toEqual({
      kind: "unavailable",
      reason: "chrome_not_installed",
    });
    // A shell too old to say is taken at its word that it can.
    expect(decide({ available: null })).toEqual({ kind: "mac", bind: true });
  });

  it("fails closed: never to a non-owner or on a server that can't bind", () => {
    expect(decide({ binding: { kind: "refused" } })).toEqual({ kind: "none" });
    expect(decide({ binding: { kind: "refused" }, canShow: false })).toEqual({ kind: "none" });
  });

  it("asks again, rather than guessing, when the binding can't be read", () => {
    expect(decide({ binding: { kind: "error" } })).toEqual({ kind: "retry" });
  });

  it("points a plain browser or view-only pane to the Mac, but not one that runs it", () => {
    expect(decide({ canShow: false, binding: bound("mac-other") })).toEqual({
      kind: "elsewhere",
      canTakeOver: false,
    });
    expect(decide({ canShow: false, binding: bound(THIS_MAC) })).toEqual({ kind: "none" });
    expect(decide({ canShow: false, binding: UNBOUND })).toEqual({ kind: "none" });
    expect(decide({ canShow: false, binding: { kind: "error" } })).toEqual({ kind: "none" });
  });
});

describe("chooseMacChrome", () => {
  const available = vi.fn(async (): Promise<{ ok: boolean; reason?: string }> => ({ ok: true }));
  const bridge = { version: 1, available } as unknown as MacChromeViewerBridge;

  beforeEach(() => {
    vi.mocked(bindSession).mockReset().mockResolvedValue(true);
    vi.mocked(macChromeDeviceId).mockResolvedValue(THIS_MAC);
    vi.mocked(readSessionBinding).mockResolvedValue(UNBOUND);
    available.mockReset().mockResolvedValue({ ok: true });
  });

  it("binds an unbound session here before showing it", async () => {
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "mac",
      bind: true,
    });
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
  });

  it("asks again when the bind fails, rather than show an unbound Chrome", async () => {
    vi.mocked(bindSession).mockResolvedValue(false);
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "retry",
    });
  });

  it("checks this Mac can run Chrome before binding", async () => {
    available.mockResolvedValue(NOT_INSTALLED);
    expect(await chooseMacChrome({ sessionId: "conv_1", bridge, readOnly: false })).toEqual({
      kind: "unavailable",
      reason: "chrome_not_installed",
    });
    expect(bindSession).not.toHaveBeenCalled();
  });

  it("moves the session here on the user's request", async () => {
    expect(await takeOverOnThisMac("conv_1")).toBe(true);
    expect(bindSession).toHaveBeenCalledWith("conv_1", THIS_MAC);
    vi.mocked(macChromeDeviceId).mockResolvedValue(null);
    expect(await takeOverOnThisMac("conv_1")).toBe(false);
  });
});
