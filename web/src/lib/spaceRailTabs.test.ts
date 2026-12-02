import { afterEach, describe, expect, it } from "vitest";

import {
  clearSpaceRailRequest,
  exitSpaceRailFullScreen,
  spaceCount,
  noteSpaceFrameConnected,
  noteSpaceStartFailed,
  requestSpaceRailTab,
  resetSpaceRailRequests,
  setSpaceNewSessionTabMaximized,
  useSpaceRailRequest,
  withSpaceFullScreen,
} from "./spaceRailTabs";

afterEach(resetSpaceRailRequests);

describe("space rail requests", () => {
  it("keeps the latest request for a session's tab until it is cleared", () => {
    requestSpaceRailTab("conv_1", "space:a");
    requestSpaceRailTab("conv_2", "space:b", { maximize: true, keepSidebar: true });
    expect(useSpaceRailRequest.getState().requested).toEqual({
      conversationId: "conv_2",
      key: "space:b",
      maximize: true,
      keepSidebar: true,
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
