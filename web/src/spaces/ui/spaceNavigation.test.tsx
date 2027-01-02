import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { setOmnigentHostConfig } from "@/lib/host";
import {
  resetSpaceNavigationTrackerForTests,
  sameServerSpacePath,
  spaceOpenIsInApp,
  useSpaceNavigate,
  useSpaceNavigationTracker,
} from "./spaceNavigation";

afterEach(resetSpaceNavigationTrackerForTests);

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

  it("remembers committed path changes across an app remount", () => {
    const location = { key: "default", state: null };
    const view = renderHook(({ path }) => useSpaceNavigationTracker(path), {
      initialProps: { path: "/space/board/" },
    });
    expect(spaceOpenIsInApp(location)).toBe(false);
    // Normalizing the trailing slash or changing only the query is not a move away.
    view.rerender({ path: "/space/board" });
    expect(spaceOpenIsInApp(location)).toBe(false);
    view.rerender({ path: "/c/session" });
    expect(spaceOpenIsInApp(location)).toBe(true);
    view.unmount();
    renderHook(() => useSpaceNavigationTracker("/space/board"));
    expect(spaceOpenIsInApp(location)).toBe(true);
    // An explicit external-open marker still wins.
    expect(spaceOpenIsInApp({ key: "default", state: { inApp: false } })).toBe(false);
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

describe("the space page a chat link opens on this server", () => {
  const origin = window.location.origin;
  const mounted = (path: string) => `/omnigent${path}`;

  afterEach(() => {
    setOmnigentHostConfig({});
    delete window.__OMNIGENT_BASE_PATH__;
  });

  it.each([
    ["a trailing slash", `${origin}/space/space_1/`],
    ["an app path", "/space/space_1"],
    ["an escaped ID", `${origin}/space/space%201`, "/space/space%201"],
  ])("reads %s", (_label, href, expected = "/space/space_1") => {
    expect(sameServerSpacePath(href, (path) => path)).toBe(expected);
  });

  it.each([
    ["another server", "https://other.example.com/space/space_1"],
    ["another page under it", `${origin}/space/space_1/edit`],
    ["a template", `${origin}/space/template/template_1`],
    ["a malformed escape", `${origin}/space/%E0%A4%A`],
    ["an app-wide query", `${origin}/space/space_1?sidebar=open`],
    ["a fragment", `${origin}/space/space_1#details`],
  ])("ignores %s", (_label, href) => {
    expect(sameServerSpacePath(href, (path) => path)).toBeNull();
  });

  it("reads a link under the deployment base path, not one beside it", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(sameServerSpacePath(`${origin}/proxy/6767/space/space_1`, (path) => path)).toBe(
      "/space/space_1",
    );
    expect(sameServerSpacePath(`${origin}/space/space_1`, (path) => path)).toBeNull();
  });

  it("reads the embedding host's link only for its own workspace", () => {
    setOmnigentHostConfig({ transformShareLink: (path) => `${origin}${path}?o=1001` });
    expect(sameServerSpacePath(`${origin}/omnigent/space/space_1?o=1001`, mounted)).toBe(
      "/space/space_1",
    );
    expect(sameServerSpacePath(`${origin}/omnigent/space/space_1?x=1&o=1001`, mounted)).toBeNull();
    expect(sameServerSpacePath(`${origin}/omnigent/space/space_1?o=2002`, mounted)).toBeNull();
    expect(sameServerSpacePath(`${origin}/omnigent/space/space_1`, mounted)).toBeNull();
    expect(sameServerSpacePath(`${origin}/space/space_1?o=1001`, mounted)).toBeNull();
  });

  it("reads a host link that routes by fragment", () => {
    setOmnigentHostConfig({
      transformShareLink: (path) => `https://host.example.com/embed#${path}`,
    });
    expect(
      sameServerSpacePath("https://host.example.com/embed#/omnigent/space/space_1", mounted),
    ).toBe("/space/space_1");
    expect(
      sameServerSpacePath("https://host.example.com/embed#/omnigent/space/space_1/", mounted),
    ).toBe("/space/space_1");
    expect(
      sameServerSpacePath("https://host.example.com/other#/omnigent/space/space_1", mounted),
    ).toBeNull();
  });

  it("reads the fragment of a host link whose own path looks like a space", () => {
    setOmnigentHostConfig({
      transformShareLink: (path) => `https://host.example.com/space/embed#${path}`,
    });
    expect(
      sameServerSpacePath("https://host.example.com/space/embed#/omnigent/space/space_1", mounted),
    ).toBe("/space/space_1");
  });
});
