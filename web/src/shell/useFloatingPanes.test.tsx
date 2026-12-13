import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";

import { paneCornersPreference } from "@/lib/paneCornersPreference";

import { useFloatingLayoutShown, useFloatingPanesShown } from "./useFloatingPanes";

const touch = vi.hoisted(() => ({ client: false }));
vi.mock("@/hooks/useTouchClient", () => ({ useTouchClient: () => touch.client }));

const listeners = new Set<() => void>();
let width = 1440;
// The browser's default font size, which a media query's rem follows; 16px unless the person set it.
let browserFontPx = 16;

/** A window `next` px wide, as its media queries report it; coarse pointers never match. */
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

function shownWith(
  floatingPanes: boolean | undefined,
  sidebarV2 = floatingPanes === true,
  hook: () => boolean = useFloatingPanesShown,
) {
  const policy = { floatingPanes, sidebarV2 };
  const wrapper = ({ children }: { children: ReactNode }) => {
    // `undefined` is an older server that doesn't list the flag.
    const { floating_panes: _listed, ...others } = FALLBACK_SERVER_INFO.features ?? {};
    const features = {
      ...(policy.floatingPanes === undefined
        ? others
        : { ...others, floating_panes: policy.floatingPanes }),
      workspace_sidebar_v2: policy.sidebarV2,
    };
    return (
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features }}>
        {children}
      </CapabilitiesProvider>
    );
  };
  const view = renderHook(() => hook(), { wrapper });
  /** The server's policy changes while the hook stays mounted. */
  const setPolicy = (next: boolean) => {
    policy.floatingPanes = next;
    view.rerender();
  };
  return { ...view, setPolicy };
}

afterEach(() => {
  touch.client = false;
  browserFontPx = 16;
  resizeTo(1440);
  act(() => paneCornersPreference.write("automatic"));
});

describe("useFloatingPanesShown", () => {
  it("floats the panes with the flag on in a window 48rem or wider", () => {
    expect(shownWith(true).result.current).toBe(true);
    expect(shownWith(false).result.current).toBe(false);
    expect(shownWith(undefined).result.current).toBe(false);
  });

  it("follows the window across 48rem, as index.css does", () => {
    const { result } = shownWith(true);
    resizeTo(767);
    expect(result.current).toBe(false);
    resizeTo(768);
    expect(result.current).toBe(true);
  });

  it("floats the panes where index.css does with a larger browser font, from 48rem", () => {
    browserFontPx = 20;
    const { result } = shownWith(true);
    resizeTo(800);
    expect(result.current).toBe(false);
    resizeTo(959);
    expect(result.current).toBe(false);
    resizeTo(960);
    expect(result.current).toBe(true);
  });

  it("lets this device's choice override the policy while sidebar v2 is on", () => {
    const { result } = shownWith(true);
    act(() => paneCornersPreference.write("sharp"));
    expect(result.current).toBe(false);
    act(() => paneCornersPreference.write("automatic"));
    expect(result.current).toBe(true);

    const policyOff = shownWith(false, true);
    act(() => paneCornersPreference.write("floating"));
    expect(policyOff.result.current).toBe(true);
  });

  it("keeps sharp corners without sidebar v2, whatever this device chose", () => {
    act(() => paneCornersPreference.write("floating"));
    expect(shownWith(false, false).result.current).toBe(false);
    expect(shownWith(undefined, false).result.current).toBe(false);
  });

  it("follows the server's policy as it changes, while this device stays on Automatic", () => {
    const view = shownWith(true, true);
    view.setPolicy(false);
    expect(view.result.current).toBe(false);
    view.setPolicy(true);
    expect(view.result.current).toBe(true);
  });

  it("keeps a touch client's panes edge to edge, whatever the policy or choice", () => {
    touch.client = true;
    act(() => paneCornersPreference.write("floating"));
    expect(shownWith(true).result.current).toBe(false);
  });
});

describe("useFloatingLayoutShown", () => {
  const layoutWith = (floatingPanes: boolean, sidebarV2: boolean) =>
    shownWith(floatingPanes, sidebarV2, useFloatingLayoutShown).result.current;

  it("keeps the floating design with either Pane corners, so only the styling changes", () => {
    expect(layoutWith(false, true)).toBe(true);
    act(() => paneCornersPreference.write("sharp"));
    expect(layoutWith(true, true)).toBe(true);
    act(() => paneCornersPreference.write("floating"));
    expect(layoutWith(false, true)).toBe(true);
  });

  it("applies only where panes could float: the design available, no touch, 48rem or wider", () => {
    expect(layoutWith(false, false)).toBe(false);
    expect(layoutWith(true, false)).toBe(true);
    resizeTo(700);
    expect(layoutWith(false, true)).toBe(false);
    resizeTo(1440);
    touch.client = true;
    expect(layoutWith(false, true)).toBe(false);
  });
});
