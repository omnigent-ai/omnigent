import { act, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  beginSpaceOpening,
  noteSpaceFrameConnected,
  noteSpaceFrameTimedOut,
  noteSpaceFullScreenUnavailable,
  noteSpaceStartFailed,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { SpaceOpeningScreen } from "./SpaceOpeningScreen";
import { renderWithSpaces } from "./testUtils";

afterEach(resetSpaceRailRequests);

const SPACE_PATH = "/space/board";
const SESSION_PATH = "/c/conv_1?space=board";

function renderAt(path: string) {
  return renderWithSpaces(<SpaceOpeningScreen />, { path, route: "*" });
}

describe("the opening screen", () => {
  it("shows nothing until a space opens from a link in this tab", () => {
    renderAt(SPACE_PATH);
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  });

  it("covers the page with the space's name while it opens", () => {
    beginSpaceOpening("board", "Launch board");
    renderAt(SPACE_PATH);
    expect(screen.getByTestId("space-opening-screen")).toHaveTextContent("Opening Launch board…");
  });

  it("names no space until its name is known", () => {
    beginSpaceOpening("board", null);
    renderAt(SPACE_PATH);
    expect(screen.getByTestId("space-opening-screen")).toHaveTextContent("Opening space…");
  });

  it("stays over the session it moves to until the space's frame connects", () => {
    beginSpaceOpening("board", "Launch board");
    const { rerender } = renderAt(SESSION_PATH);
    expect(screen.getByTestId("space-opening-screen")).toBeInTheDocument();
    act(() => noteSpaceFrameConnected("board"));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
    rerender(<SpaceOpeningScreen />);
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  });

  it("ignores a frame that connected before the open began", () => {
    noteSpaceFrameConnected("board");
    beginSpaceOpening("board", "Launch board");
    renderAt(SPACE_PATH);
    expect(screen.getByTestId("space-opening-screen")).toBeInTheDocument();
  });

  it("gives way when the session can't show the space", () => {
    beginSpaceOpening("board", "Launch board");
    renderAt(SESSION_PATH);
    act(() => noteSpaceFullScreenUnavailable({ conversationId: "conv_1", spaceId: "board" }));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  });

  it("gives way when a start beside the space fails", () => {
    beginSpaceOpening("board", "Launch board");
    renderAt("/?space=board");
    act(() => noteSpaceStartFailed("board"));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  });

  it("gives way when the space's frame misses its connection deadline", () => {
    beginSpaceOpening("board", "Launch board");
    renderAt(SESSION_PATH);
    act(() => noteSpaceFrameTimedOut("board"));
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
  });

  it("gives way when the viewer leaves the open for another page", () => {
    beginSpaceOpening("board", "Launch board");
    renderAt("/inbox");
    expect(screen.queryByTestId("space-opening-screen")).toBeNull();
    expect(useSpaceRailRequest.getState().opening).toBeNull();
  });
});
