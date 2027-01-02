import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Host } from "./useHosts";

const state = vi.hoisted(() => ({
  features: { desktop_viewer: true } as Record<string, boolean>,
  hosts: undefined as Partial<Host>[] | undefined,
  userId: "owner@example.com" as string | null,
  hostsEnabled: [] as boolean[],
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ features: state.features }),
}));
vi.mock("@/lib/capabilities", () => ({
  isFeatureEnabled: (info: { features: Record<string, boolean> }, key: string) =>
    info.features[key] === true,
}));
vi.mock("@/lib/identity", () => ({ getCurrentUserId: () => state.userId }));
vi.mock("./useHosts", () => ({
  useHosts: (options: { enabled?: boolean }) => {
    state.hostsEnabled.push(options.enabled ?? true);
    return { data: options.enabled === false ? undefined : state.hosts };
  },
}));

import { hostOwnedByCurrentUser, useDesktopViewerAvailable } from "./useDesktopViewerAvailable";

const HOST = "c2d81b1a6812ae1cf32221c5a2a70ba0";

beforeEach(() => {
  state.features = { desktop_viewer: true };
  state.hosts = [{ host_id: HOST, owner: "owner@example.com", desktop_viewer_supported: true }];
  state.userId = "owner@example.com";
  state.hostsEnabled = [];
});

describe("useDesktopViewerAvailable", () => {
  it("is available for the owner of a host that supports it", () => {
    expect(renderHook(() => useDesktopViewerAvailable(HOST)).result.current).toBe(true);
  });

  it("is unavailable, and lists no hosts, while the feature is off", () => {
    state.features = {};
    expect(renderHook(() => useDesktopViewerAvailable(HOST)).result.current).toBe(false);
    expect(state.hostsEnabled).toEqual([false]);
  });

  it("is unavailable for a session with no host", () => {
    expect(renderHook(() => useDesktopViewerAvailable(null)).result.current).toBe(false);
    expect(state.hostsEnabled).toEqual([false]);
  });

  it.each([
    ["the host lacks it", { desktop_viewer_supported: false }],
    ["an older server omits it", { desktop_viewer_supported: undefined }],
    ["someone else owns the host", { owner: "stranger@example.com" }],
  ])("is unavailable when %s", (_case, change) => {
    state.hosts = [{ ...state.hosts![0], ...change }];
    expect(renderHook(() => useDesktopViewerAvailable(HOST)).result.current).toBe(false);
  });

  it("is unavailable while the hosts list loads", () => {
    state.hosts = undefined;
    expect(renderHook(() => useDesktopViewerAvailable(HOST)).result.current).toBe(false);
  });
});

describe("hostOwnedByCurrentUser", () => {
  it("treats the local server's reserved owner as the signed-out local user", () => {
    expect(hostOwnedByCurrentUser({ owner: "local" }, null)).toBe(true);
    expect(hostOwnedByCurrentUser({ owner: "local" }, "local")).toBe(true);
    expect(hostOwnedByCurrentUser({ owner: "local" }, "owner@example.com")).toBe(false);
  });
});
