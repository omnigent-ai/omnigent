// Guards which messages the Chrome browser tab still sends while Draw is open.
import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  openTool,
  resetDesignTools,
  useDesignTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";
import {
  actsOnPage,
  chromeBrowserDesignTabId,
  useChromeBrowserDrawing,
} from "./chromeBrowserDrawing";
import type { ChromeBrowserClientMessage } from "./chromeBrowserProtocol";

afterEach(() => {
  resetDesignTools();
  vi.restoreAllMocks();
});

it("subscribes to drawing only while the Chrome feature is enabled", () => {
  const subscribe = vi.spyOn(useDesignTools, "subscribe");
  const { result, rerender } = renderHook(({ session }) => useChromeBrowserDrawing(session), {
    initialProps: { session: null as string | null },
  });
  expect(result.current).toBe(false);
  expect(subscribe).not.toHaveBeenCalled();
  rerender({ session: "session" });
  expect(subscribe).toHaveBeenCalled();
  act(() => openTool(chromeBrowserDesignTabId("session"), "draw"));
  expect(result.current).toBe(true);
  rerender({ session: null });
  expect(result.current).toBe(false);
  subscribe.mockClear();
  act(() => openTool(chromeBrowserDesignTabId(""), "draw"));
  rerender({ session: "" });
  expect(result.current).toBe(false);
  expect(subscribe).not.toHaveBeenCalled();
});

const POINT = { x: 1, y: 2, button: "left", buttons: 1, modifiers: 0 } as const;
const KEY = { key: "a", code: "KeyA", key_code: 65, modifiers: 0 } as const;

describe("actsOnPage", () => {
  it.each<ChromeBrowserClientMessage>([
    { type: "mouse", event: "down", ...POINT },
    { type: "key", event: "down", ...KEY },
    { type: "text", text: "pasted" },
    { type: "navigate", url: "https://example.com/" },
    { type: "back" },
    { type: "forward" },
    { type: "reload" },
    { type: "select_tab", id: "t2" },
    { type: "new_tab" },
    { type: "close_tab", id: "t2" },
  ])("holds back $type while drawing", (message) => {
    expect(actsOnPage(message)).toBe(true);
  });

  it.each<ChromeBrowserClientMessage>([
    { type: "frame_ack", seq: 1 },
    { type: "resize", width: 640, height: 400, device_scale_factor: 2 },
  ])("lets the stream's own $type go", (message) => {
    expect(actsOnPage(message)).toBe(false);
  });
});
