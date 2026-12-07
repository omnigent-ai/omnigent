import { afterEach, describe, expect, it } from "vitest";

import {
  beginSpaceOpening,
  clearSpaceRailRequest,
  endSpaceOpening,
  exitSpaceRailFullScreen,
  spaceCount,
  noteSpaceFrameConnected,
  noteSpaceFullScreenUnavailable,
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

describe("a space opened from a link in this tab", () => {
  it("counts its frame connections, failed starts and frame timeouts from the moment it begins", () => {
    noteSpaceFrameConnected("space-a");
    beginSpaceOpening("space-a", "Board");
    expect(useSpaceRailRequest.getState().opening).toEqual({
      spaceId: "space-a",
      name: "Board",
      connections: 1,
      failures: 0,
      timeouts: 0,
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

  it("is unaffected by a failed start that predates it", () => {
    noteSpaceStartFailed("space-a");
    beginSpaceOpening("space-a", null);
    expect(spaceCount(useSpaceRailRequest.getState().failedStarts, "space-a")).toBe(1);
    expect(useSpaceRailRequest.getState().opening?.failures).toBe(1);
  });
});
