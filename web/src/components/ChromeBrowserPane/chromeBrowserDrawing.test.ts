// Guards which messages the Chrome browser tab still sends while Draw is open.
import { describe, expect, it } from "vitest";
import { actsOnPage } from "./chromeBrowserDrawing";
import type { ChromeBrowserClientMessage } from "./chromeBrowserProtocol";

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
