import { describe, expect, it } from "vitest";

import { availableViewModes, resolveMainView } from "./TerminalFirstContext";

describe("resolveMainView", () => {
  it("shows Desktop only while it is chosen and available", () => {
    expect(resolveMainView({ desktopChosen: true, desktopAvailable: true, panelOpen: true })).toBe(
      "desktop",
    );
  });

  it("falls back to the chat or terminal view when Desktop isn't available", () => {
    expect(
      resolveMainView({ desktopChosen: true, desktopAvailable: false, panelOpen: false }),
    ).toBe("chat");
    expect(resolveMainView({ desktopChosen: true, desktopAvailable: false, panelOpen: true })).toBe(
      "terminal",
    );
    expect(
      resolveMainView({ desktopChosen: false, desktopAvailable: true, panelOpen: false }),
    ).toBe("chat");
  });

  it("shows a user shell opened over a chosen Desktop", () => {
    expect(
      resolveMainView({
        desktopChosen: true,
        desktopAvailable: true,
        panelOpen: true,
        isShellView: true,
      }),
    ).toBe("terminal");
  });
});

describe("availableViewModes", () => {
  it("offers Terminal only to terminal-first sessions and Desktop only when available", () => {
    expect(availableViewModes({ isTerminalFirst: true, desktopAvailable: true })).toEqual([
      "chat",
      "terminal",
      "desktop",
    ]);
    expect(availableViewModes({ isTerminalFirst: false, desktopAvailable: true })).toEqual([
      "chat",
      "desktop",
    ]);
    expect(availableViewModes({ isTerminalFirst: true })).toEqual(["chat", "terminal"]);
    expect(availableViewModes({ isTerminalFirst: false })).toEqual(["chat"]);
  });
});
