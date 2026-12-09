import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { spaceOpenKeepsSidebar, useSpaceNavigate } from "./spaceNavigation";

describe("whether opening a space full screen leaves the sidebar as it is", () => {
  it("keeps it for an open from inside Omnigent", () => {
    expect(spaceOpenKeepsSidebar({ key: "k1", state: null })).toBe(true);
  });

  it("closes it for the page the browser loaded from a link", () => {
    expect(spaceOpenKeepsSidebar({ key: "default", state: null })).toBe(false);
  });

  it("follows link state that says so", () => {
    expect(spaceOpenKeepsSidebar({ key: "k1", state: { keepSidebar: false } })).toBe(false);
    expect(spaceOpenKeepsSidebar({ key: "default", state: { keepSidebar: true } })).toBe(true);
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
    expect(spaceOpenKeepsSidebar(result.current.location)).toBe(true);
    expect(result.current.location.state).toEqual({ keepSidebar: true });
  });

  it("leaves other pages' state alone", () => {
    const { result } = setup();
    act(() => result.current.navigate("/c/conv_1"));
    expect(result.current.location.state).toBeNull();
  });
});
