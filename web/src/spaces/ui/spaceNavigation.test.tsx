import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { spaceOpenIsInApp, useSpaceNavigate } from "./spaceNavigation";

describe("whether a space page was opened from inside Omnigent", () => {
  it("is true for an open from inside Omnigent", () => {
    expect(spaceOpenIsInApp({ key: "k1", state: null })).toBe(true);
  });

  it("is false for the page the browser loaded from a link", () => {
    expect(spaceOpenIsInApp({ key: "default", state: null })).toBe(false);
  });

  it("follows link state that says so", () => {
    expect(spaceOpenIsInApp({ key: "k1", state: { inApp: false } })).toBe(false);
    expect(spaceOpenIsInApp({ key: "default", state: { inApp: true } })).toBe(true);
  });
});

describe("opening pages from space code", () => {
  function setup() {
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MemoryRouter>{children}</MemoryRouter>
    );
    return renderHook(() => ({ navigate: useSpaceNavigate(), location: useLocation() }), {
      wrapper,
    });
  }

  it("opens another space as an open from inside Omnigent", () => {
    const { result } = setup();
    act(() => result.current.navigate("/space/board?x=1"));
    expect(result.current.location.pathname).toBe("/space/board");
    expect(spaceOpenIsInApp(result.current.location)).toBe(true);
    expect(result.current.location.state).toEqual({ inApp: true });
  });

  it("leaves other pages' state alone", () => {
    const { result } = setup();
    act(() => result.current.navigate("/c/conv_1"));
    expect(result.current.location.state).toBeNull();
  });
});
