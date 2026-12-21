// Owner board settings: a live settings connection replaces the timed re-read, and it re-reads on push and reconnect.
import { act, cleanup, render, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { watchProjectSettings } from "@/lib/ticketActivityUpdates";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { useOwnerSettingsPush } from "./useTicketActivityPush";

const link = vi.hoisted(() => ({
  connected: false,
  routed: true,
  statusListeners: new Set<() => void>(),
  capable: true,
  settingsCapable: true,
  settingsListener: null as null | ((frame: unknown) => void),
}));

vi.mock("@/lib/sessionUpdatesSocket", () => ({
  factorySettingsSocket: {
    isConnected: () => link.connected,
    routesToProject: () => link.routed,
    subscribeStatus: (listener: () => void) => {
      link.statusListeners.add(listener);
      return () => link.statusListeners.delete(listener);
    },
    subscribe: () => () => {},
    start: () => {},
    stop: () => {},
  },
  factoryUpdatesSocket: { subscribe: () => () => {}, setWatchedTickets: () => {} },
  setFactoryUpdatesProject: () => {},
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () =>
    link.capable
      ? {
          factory_project_updates: true,
          factory_project_settings_changes: link.settingsCapable,
        }
      : {},
}));

vi.mock("@/lib/ticketActivityUpdates", () => ({
  showFactoryProject: () => () => {},
  watchTicketActivity: () => () => {},
  watchProjectSettings: vi.fn((listener: (frame: unknown) => void) => {
    link.settingsListener = listener;
    return () => {
      link.settingsListener = null;
    };
  }),
}));

function setConnected(connected: boolean): void {
  link.connected = connected;
  act(() => {
    for (const listener of link.statusListeners) listener();
  });
}

function wrapperFor(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

beforeEach(() => {
  link.connected = false;
  link.routed = true;
  link.capable = true;
  link.settingsCapable = true;
  link.statusListeners.clear();
  link.settingsListener = null;
  vi.mocked(watchProjectSettings).mockClear();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useOwnerSettingsPush", () => {
  it("invalidates settings on settings_changed for its project and once per snapshot ack", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useOwnerSettingsPush("project-one", true), {
      wrapper: wrapperFor(client),
    });
    const key = { queryKey: factoryKeys.settings("project-one") };
    link.settingsListener?.({ type: "settings_changed", project_id: "project-one" });
    expect(invalidate).toHaveBeenLastCalledWith(key);
    invalidate.mockClear();
    link.settingsListener?.({ type: "settings_changed", project_id: "project-two" });
    expect(invalidate).not.toHaveBeenCalled();
    link.settingsListener?.({ type: "snapshot", items: [] });
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenLastCalledWith(key);
  });

  it("reports live only while connected to the project route", () => {
    const client = new QueryClient();
    const { result } = renderHook(() => useOwnerSettingsPush("project-one", true), {
      wrapper: wrapperFor(client),
    });
    expect(result.current).toBe(false);
    setConnected(true);
    expect(result.current).toBe(true);
    link.routed = false;
    setConnected(false);
    setConnected(true);
    expect(result.current).toBe(false);
  });

  it("neither watches nor reports live for a viewer who is not the owner", () => {
    const client = new QueryClient();
    link.connected = true;
    const { result } = renderHook(() => useOwnerSettingsPush("project-one", false), {
      wrapper: wrapperFor(client),
    });
    expect(watchProjectSettings).not.toHaveBeenCalled();
    expect(result.current).toBe(false);
  });
});

describe("CardStatusProvider settings clock", () => {
  function settingsRefetches(spy: ReturnType<typeof vi.spyOn>): number {
    return spy.mock.calls.filter(
      ([filter]: unknown[]) =>
        JSON.stringify((filter as { queryKey: unknown }).queryKey) ===
        JSON.stringify(factoryKeys.settings("project-one")),
    ).length;
  }

  function renderBoard(client: QueryClient) {
    return render(
      <QueryClientProvider client={client}>
        <CardStatusProvider projectId="project-one" enabled visible refreshSettings watchSettings>
          {null}
        </CardStatusProvider>
      </QueryClientProvider>,
    );
  }

  it("polls settings while the push channel is not live, and stops once it is", () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    renderBoard(client);
    act(() => vi.advanceTimersByTime(31_000));
    expect(settingsRefetches(refetch)).toBeGreaterThan(0);

    setConnected(true);
    refetch.mockClear();
    act(() => vi.advanceTimersByTime(62_000));
    expect(settingsRefetches(refetch)).toBe(0);

    setConnected(false);
    act(() => vi.advanceTimersByTime(31_000));
    expect(settingsRefetches(refetch)).toBeGreaterThan(0);
  });

  it("keeps the poll when the server lacks the settings capability", () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    link.settingsCapable = false;
    link.connected = true;
    renderBoard(client);
    act(() => vi.advanceTimersByTime(31_000));
    expect(watchProjectSettings).not.toHaveBeenCalled();
    expect(settingsRefetches(refetch)).toBeGreaterThan(0);
  });

  it("keeps polling when the route fell back to the root socket", () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    link.routed = false;
    link.connected = true;
    renderBoard(client);
    act(() => vi.advanceTimersByTime(31_000));
    expect(settingsRefetches(refetch)).toBeGreaterThan(0);
  });
});
