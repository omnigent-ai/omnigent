import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DesktopWindowContext } from "./useIsMobileViewport";
import { usePreventsKeyboardSubmit } from "./usePreventsKeyboardSubmit";

interface Device {
  width: number;
  coarse: boolean;
}

/** Answer width and pointer queries as `device`; `change` listeners run on `setDevice`. */
function mockDevice(initial: Device) {
  let device = initial;
  const listeners = new Set<() => void>();
  const base = window.matchMedia;
  vi.spyOn(window, "matchMedia").mockImplementation((query: string) => {
    const min = query.match(/\(min-width: ([\d.]+)px\)/);
    const max = query.match(/\(max-width: ([\d.]+)px\)/);
    const pointer = query.match(/\(pointer: (coarse|fine)\)/);
    const matches = pointer
      ? (pointer[1] === "coarse") === device.coarse
      : (!min || device.width >= Number(min[1])) && (!max || device.width <= Number(max[1]));
    return {
      ...base(query),
      media: query,
      matches,
      addEventListener: (_type: string, listener: () => void) => {
        listeners.add(listener);
      },
      removeEventListener: (_type: string, listener: () => void) => {
        listeners.delete(listener);
      },
    } as unknown as MediaQueryList;
  });
  return (next: Device) => {
    device = next;
    for (const listener of [...listeners]) listener();
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("usePreventsKeyboardSubmit", () => {
  it.each([
    ["a wide desktop browser window", { width: 1440, coarse: false }, false],
    // The mobile layout starts below 1181px; a laptop window this wide still has a keyboard.
    ["a half-screen desktop browser window", { width: 1000, coarse: false }, false],
    ["a narrow desktop browser window", { width: 800, coarse: false }, false],
    ["a phone-width browser window", { width: 390, coarse: false }, true],
    ["a phone", { width: 390, coarse: true }, true],
    ["a tablet in landscape", { width: 1180, coarse: true }, true],
    // The desktop layout keeps Enter-to-send for a touch pointer too, e.g. an iPad Pro in
    // landscape with a Magic Keyboard.
    ["a large touch screen", { width: 1440, coarse: true }, false],
  ])("for %s", (_name, device, prevents) => {
    mockDevice(device);
    expect(renderHook(() => usePreventsKeyboardSubmit()).result.current).toBe(prevents);
  });

  it.each([
    ["a phone-width", { width: 390, coarse: false }],
    ["a wide touch-screen", { width: 1440, coarse: true }],
    ["a phone-width touch-screen", { width: 390, coarse: true }],
  ])("keeps Enter-to-send in %s desktop app window", (_name, device) => {
    mockDevice(device);
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    expect(renderHook(() => usePreventsKeyboardSubmit()).result.current).toBe(false);
  });

  it.each([
    ["a phone-width", { width: 390, coarse: false }],
    ["a touch-screen", { width: 390, coarse: true }],
  ])(
    "keeps Enter-to-send in %s desktop window such as the floating New Agent panel",
    (_name, device) => {
      mockDevice(device);
      const wrapper = ({ children }: { children: ReactNode }) => (
        <DesktopWindowContext.Provider value={true}>{children}</DesktopWindowContext.Provider>
      );
      expect(renderHook(() => usePreventsKeyboardSubmit(), { wrapper }).result.current).toBe(false);
    },
  );

  it("follows the window as it is resized", () => {
    const setDevice = mockDevice({ width: 1000, coarse: false });
    const { result } = renderHook(() => usePreventsKeyboardSubmit());
    expect(result.current).toBe(false);

    act(() => setDevice({ width: 390, coarse: false }));
    expect(result.current).toBe(true);

    act(() => setDevice({ width: 1000, coarse: false }));
    expect(result.current).toBe(false);
  });
});
