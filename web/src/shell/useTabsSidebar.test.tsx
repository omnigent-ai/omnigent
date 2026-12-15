import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";

import { useWideTabsSidebar } from "./useTabsSidebar";

const touch = vi.hoisted(() => ({ client: false }));
vi.mock("@/hooks/useTouchClient", () => ({ useTouchClient: () => touch.client }));

const listeners = new Set<() => void>();
let width = 1440;
// The browser's default font size, which a media query's rem follows; 16px unless the person set it.
let browserFontPx = 16;

/** A window `next` px wide, as its media queries report it. */
function resizeTo(next: number) {
  width = next;
  act(() => listeners.forEach((listener) => listener()));
}

vi.spyOn(window, "matchMedia").mockImplementation(
  (query: string) =>
    ({
      get matches() {
        const min = /min-width:\s*([\d.]+)(px|rem)/.exec(query);
        if (min === null) return false;
        return width >= Number(min[1]) * (min[2] === "rem" ? browserFontPx : 1);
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
  touch.client = false;
  browserFontPx = 16;
  resizeTo(1440);
});

describe("useWideTabsSidebar", () => {
  it("applies with sidebar v2 on a pointer client 48rem or wider", () => {
    expect(wideWith(true).result.current).toBe(true);
    expect(wideWith(false).result.current).toBe(false);
    touch.client = true;
    expect(wideWith(true).result.current).toBe(false);
  });

  it("follows the window across 48rem", () => {
    const { result } = wideWith(true);
    resizeTo(767);
    expect(result.current).toBe(false);
    resizeTo(768);
    expect(result.current).toBe(true);
  });

  it("reads 48rem from a larger browser font", () => {
    browserFontPx = 20;
    const { result } = wideWith(true);
    resizeTo(959);
    expect(result.current).toBe(false);
    resizeTo(960);
    expect(result.current).toBe(true);
  });
});
