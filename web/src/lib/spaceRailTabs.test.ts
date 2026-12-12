import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SPACE_FULL_SCREEN_STORAGE_KEY, sessionSpaceKey } from "./spaceFullScreenPreferences";
import {
  beginSpaceOpening,
  clearSpaceRailRequest,
  endSpaceOpening,
  exitSpaceRailFullScreen,
  spaceCount,
  noteSpaceFrameConnected,
  noteSpaceFrameTimedOut,
  noteSpaceFullScreenUnavailable,
  noteSpaceStartFailed,
  rememberSessionSpaceFullScreen,
  rememberSpaceFullScreen,
  rememberSpaceFullScreenInSession,
  requestSpaceRailTab,
  resetSpaceRailRequests,
  sessionSpaceOpensFullScreen,
  setShownSpaceId,
  setSpaceNewSessionTabMaximized,
  spaceOpensFullScreen,
  useSpaceRailRequest,
  withSpaceFullScreen,
} from "./spaceRailTabs";

beforeEach(() => localStorage.clear());
afterEach(() => {
  resetSpaceRailRequests();
  localStorage.clear();
});

/** Loads the store again, as a page reload does, and returns its remembered modes. */
async function reloadRememberedModes() {
  vi.resetModules();
  const reloaded = await import("./spaceRailTabs");
  return reloaded.useSpaceRailRequest.getState();
}

describe("remembered full-screen modes", () => {
  it("opens a space full screen when nothing is remembered", () => {
    expect(spaceOpensFullScreen("space-a")).toBe(true);
  });

  it("opens a space docked in a session when nothing is remembered there", () => {
    expect(sessionSpaceOpensFullScreen("conv_1", "space-a")).toBe(false);
  });

  it("remembers a space's mode for every session, and survives a reload", async () => {
    rememberSpaceFullScreen("space-a", false);

    expect(spaceOpensFullScreen("space-a")).toBe(false);
    const reloaded = await reloadRememberedModes();
    expect(reloaded.fullScreenBySpace.get("space-a")).toBe(false);
  });

  it("remembers a session's mode for one space only, and survives a reload", async () => {
    rememberSessionSpaceFullScreen("conv_1", "space-a", true);

    expect(sessionSpaceOpensFullScreen("conv_1", "space-a")).toBe(true);
    expect(sessionSpaceOpensFullScreen("conv_2", "space-a")).toBe(false);
    expect(sessionSpaceOpensFullScreen("conv_1", "space-b")).toBe(false);
    const reloaded = await reloadRememberedModes();
    expect(reloaded.fullScreenBySessionSpace.get(sessionSpaceKey("conv_1", "space-a"))).toEqual({
      sessionId: "conv_1",
      spaceId: "space-a",
      fullScreen: true,
    });
  });

  it("remembers a viewer's choice for the space and for that session together", () => {
    rememberSpaceFullScreenInSession("conv_1", "space-a", false);

    expect(spaceOpensFullScreen("space-a")).toBe(false);
    expect(sessionSpaceOpensFullScreen("conv_1", "space-a")).toBe(false);
    expect(useSpaceRailRequest.getState().fullScreenBySessionSpace.size).toBe(1);
  });

  it("writes storage only when a remembered mode changes", () => {
    rememberSpaceFullScreen("space-a", true);
    const stored = localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY);
    rememberSpaceFullScreen("space-a", true);
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBe(stored);
  });

  it("forgets the remembered modes, in memory and in storage, with the other requests", () => {
    rememberSpaceFullScreenInSession("conv_1", "space-a", false);
    resetSpaceRailRequests();

    expect(spaceOpensFullScreen("space-a")).toBe(true);
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBeNull();
  });

  it("doesn't let the remembered modes change the left sidebar", () => {
    // Full screen is a panel mode: the store holds no sidebar state, only the panel's requests.
    rememberSpaceFullScreenInSession("conv_1", "space-a", true);
    requestSpaceRailTab("conv_1", "space:space-a", { maximize: true });
    expect(useSpaceRailRequest.getState()).not.toHaveProperty("sidebarOpen");
    expect(useSpaceRailRequest.getState().requested).toEqual({
      conversationId: "conv_1",
      key: "space:space-a",
      maximize: true,
    });
  });

  it("tracks the space the page's own side panel shows, and clears it", () => {
    setShownSpaceId("space-a");
    expect(useSpaceRailRequest.getState().shownSpaceId).toBe("space-a");
    setShownSpaceId(null);
    expect(useSpaceRailRequest.getState().shownSpaceId).toBeNull();
  });
});

describe("space rail requests", () => {
  it("keeps the latest request for a session's tab until it is cleared", () => {
    requestSpaceRailTab("conv_1", "space:a");
    requestSpaceRailTab("conv_2", "space:b", { maximize: true });
    expect(useSpaceRailRequest.getState().requested).toEqual({
      conversationId: "conv_2",
      key: "space:b",
      maximize: true,
    });
    clearSpaceRailRequest();
    expect(useSpaceRailRequest.getState().requested).toBeNull();
  });

  it("takes a session's tab out of full screen, or the space beside New session", () => {
    setSpaceNewSessionTabMaximized(true);
    exitSpaceRailFullScreen("conv_1");
    expect(useSpaceRailRequest.getState()).toMatchObject({
      exitFullScreen: { conversationId: "conv_1" },
      newSessionMaximized: true,
    });
    exitSpaceRailFullScreen(null);
    expect(useSpaceRailRequest.getState().newSessionMaximized).toBe(false);
  });

  it("names the space filling the screen in a path, keeping its query and hash", () => {
    expect(withSpaceFullScreen("/c/conv_1", "a")).toBe("/c/conv_1?space=a");
    expect(withSpaceFullScreen("/?prompt=x%3Fy&space_start=a#end", "a")).toBe(
      "/?prompt=x%3Fy&space_start=a&space=a#end",
    );
  });
});

describe("per-space counts", () => {
  it("counts a space whose ID is also an Object property like any other", () => {
    expect(spaceCount({}, "constructor")).toBe(0);
    noteSpaceFrameConnected("constructor");
    noteSpaceFrameConnected("constructor");
    noteSpaceStartFailed("constructor");
    const state = useSpaceRailRequest.getState();
    expect(spaceCount(state.frameConnections, "constructor")).toBe(2);
    expect(spaceCount(state.failedStarts, "constructor")).toBe(1);
    expect(spaceCount(state.frameConnections, "toString")).toBe(0);
  });
});

describe("a space opened from a link in this tab", () => {
  it("counts its frame connections, failed starts and frame timeouts from the moment it begins", () => {
    // Earlier events, of each kind, belong to the past: they don't dismiss a new opening screen.
    noteSpaceFrameConnected("space-a");
    noteSpaceStartFailed("space-a");
    noteSpaceFrameTimedOut("space-a");
    beginSpaceOpening("space-a", "Board");
    expect(useSpaceRailRequest.getState().opening).toEqual({
      spaceId: "space-a",
      name: "Board",
      connections: 1,
      failures: 1,
      timeouts: 1,
    });
  });

  it("keeps its baseline when the name arrives later, and takes the name once known", () => {
    beginSpaceOpening("space-a", null);
    noteSpaceFrameConnected("space-a");
    beginSpaceOpening("space-a", "Board");
    expect(useSpaceRailRequest.getState().opening).toMatchObject({
      name: "Board",
      connections: 0,
    });
  });

  it("ends only for the space it names, or for any space when none is named", () => {
    beginSpaceOpening("space-a", "Board");
    endSpaceOpening("space-b");
    expect(useSpaceRailRequest.getState().opening?.spaceId).toBe("space-a");
    endSpaceOpening("space-a");
    expect(useSpaceRailRequest.getState().opening).toBeNull();
    beginSpaceOpening("space-a", null);
    endSpaceOpening();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("forgets the opening screen with the other requests", () => {
    beginSpaceOpening("space-a", null);
    resetSpaceRailRequests();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });

  it("forgets a can't-show mark left by an earlier visit to the space", () => {
    noteSpaceFullScreenUnavailable({ conversationId: "conv_1", spaceId: "space-a" });
    beginSpaceOpening("space-a", null);
    expect(useSpaceRailRequest.getState().fullScreenUnavailable).toBeNull();
  });

  it("keeps a can't-show mark for another space", () => {
    noteSpaceFullScreenUnavailable({ conversationId: "conv_1", spaceId: "space-b" });
    beginSpaceOpening("space-a", null);
    expect(useSpaceRailRequest.getState().fullScreenUnavailable).toEqual({
      conversationId: "conv_1",
      spaceId: "space-b",
    });
  });
});
