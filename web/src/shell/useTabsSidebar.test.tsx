// The tabs sidebar's wide-window controls: on with sidebar v2 for a pointer client in a window
// 48rem or wider, and off for touch clients and narrower windows.

import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";

import { useWideTabsSidebar } from "./useTabsSidebar";

const listeners = new Set<() => void>();
let width = 1440;
/** Whether the primary pointer is a finger, as `(pointer: coarse)` reports it. */
let coarsePointer = false;

/** A window `next` px wide, as its media queries report it. */
function resizeTo(next: number) {
  width = next;
  act(() => listeners.forEach((listener) => listener()));
}

vi.spyOn(window, "matchMedia").mockImplementation(
  (query: string) =>
    ({
      get matches() {
        if (query === "(pointer: coarse)") return coarsePointer;
        const min = /min-width:\s*([\d.]+)rem/.exec(query);
        // A rem is the browser's default 16px here.
        return min !== null && width >= Number(min[1]) * 16;
      },
      media: query,
      addEventListener: (_type: string, listener: () => void) => listeners.add(listener),
      removeEventListener: (_type: string, listener: () => void) => listeners.delete(listener),
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
      onchange: null,
    }) as unknown as MediaQueryList,
);

function wideWith(sidebarV2: boolean) {
  const features = { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: sidebarV2 };
  const wrapper = ({ children }: { children: ReactNode }) => (
    <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features }}>
      {children}
    </CapabilitiesProvider>
  );
  return renderHook(() => useWideTabsSidebar(), { wrapper });
}

afterEach(() => {
  coarsePointer = false;
  resizeTo(1440);
});

describe("useWideTabsSidebar", () => {
  it("applies with sidebar v2 on a pointer client 48rem or wider", () => {
    expect(wideWith(true).result.current).toBe(true);
    expect(wideWith(false).result.current).toBe(false);
    coarsePointer = true;
    expect(wideWith(true).result.current).toBe(false);
  });

  it("follows the window across 48rem", () => {
    const { result } = wideWith(true);
    resizeTo(767);
    expect(result.current).toBe(false);
    resizeTo(768);
    expect(result.current).toBe(true);
  });
});
