import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  claimChatPaneTasksHost,
  claimChatPaneViewToggleHost,
  releaseChatPaneTasksHost,
  useChatPaneTasksHost,
  releaseChatPaneViewToggleHost,
  useChatPaneViewToggleHost,
  useChatPaneViewToggleHostRef,
} from "./chatPaneToolbarHost";

const hostOf = (conversationId: string) =>
  renderHook(() => useChatPaneViewToggleHost(conversationId)).result.current;

describe("the chat pane's Chat/Terminal switch host", () => {
  it("keeps the newer strip's spot when the older strip lets go after it", () => {
    // Back to Chat: the lone chat strip mounts, then the Terminal view's strip releases.
    const terminalStrip = document.createElement("span");
    const chatStrip = document.createElement("span");
    claimChatPaneViewToggleHost("session-a", terminalStrip);
    claimChatPaneViewToggleHost("session-a", chatStrip);
    releaseChatPaneViewToggleHost("session-a", terminalStrip);
    expect(hostOf("session-a")).toBe(chatStrip);
    releaseChatPaneViewToggleHost("session-a", chatStrip);
    expect(hostOf("session-a")).toBeNull();
  });

  it("hands the spot back to an earlier claim still held", () => {
    const first = document.createElement("span");
    const second = document.createElement("span");
    claimChatPaneViewToggleHost("session-b", first);
    claimChatPaneViewToggleHost("session-b", second);
    releaseChatPaneViewToggleHost("session-b", second);
    expect(hostOf("session-b")).toBe(first);
    releaseChatPaneViewToggleHost("session-b", first);
  });

  it("never lets a fallback claim outrank another strip's, whichever claimed last", () => {
    const paneRow = document.createElement("span");
    const chatRow = document.createElement("span");
    claimChatPaneViewToggleHost("session-d", chatRow, { fallback: true });
    expect(hostOf("session-d")).toBe(chatRow);
    claimChatPaneViewToggleHost("session-d", paneRow);
    expect(hostOf("session-d")).toBe(paneRow);
    // The chat row remounting, as a closed split brings it back, still yields to the pane row.
    releaseChatPaneViewToggleHost("session-d", chatRow);
    claimChatPaneViewToggleHost("session-d", chatRow, { fallback: true });
    expect(hostOf("session-d")).toBe(paneRow);
    releaseChatPaneViewToggleHost("session-d", paneRow);
    expect(hostOf("session-d")).toBe(chatRow);
    releaseChatPaneViewToggleHost("session-d", chatRow);
    expect(hostOf("session-d")).toBeNull();
  });

  it("releases from a ref callback only the element that callback claimed", () => {
    const { result: terminalRef } = renderHook(() => useChatPaneViewToggleHostRef("session-c"));
    const { result: chatRef } = renderHook(() => useChatPaneViewToggleHostRef("session-c"));
    const terminalStrip = document.createElement("span");
    const chatStrip = document.createElement("span");
    terminalRef.current(terminalStrip);
    chatRef.current(chatStrip);
    terminalRef.current(null);
    expect(hostOf("session-c")).toBe(chatStrip);
    chatRef.current(null);
    expect(hostOf("session-c")).toBeNull();
  });
});

describe("the chat card's task preview host", () => {
  const tasksHostOf = (conversationId: string) =>
    renderHook(() => useChatPaneTasksHost(conversationId)).result.current;

  it("keeps a newer row's spot when an older row lets go after it", () => {
    const older = document.createElement("span");
    const newer = document.createElement("span");
    claimChatPaneTasksHost("session-t", older);
    claimChatPaneTasksHost("session-t", newer);
    releaseChatPaneTasksHost("session-t", older);
    expect(tasksHostOf("session-t")).toBe(newer);
    releaseChatPaneTasksHost("session-t", newer);
    expect(tasksHostOf("session-t")).toBeNull();
  });

  it("is per session", () => {
    const row = document.createElement("span");
    claimChatPaneTasksHost("session-u", row);
    expect(tasksHostOf("session-v")).toBeNull();
    releaseChatPaneTasksHost("session-u", row);
  });

  it("gives a pane row's claim the spot over the card row's fallback, whichever came last", () => {
    const paneRow = document.createElement("span");
    const cardRow = document.createElement("span");
    claimChatPaneTasksHost("session-w", paneRow);
    claimChatPaneTasksHost("session-w", cardRow, { fallback: true });
    expect(tasksHostOf("session-w")).toBe(paneRow);
    releaseChatPaneTasksHost("session-w", paneRow);
    expect(tasksHostOf("session-w")).toBe(cardRow);
    releaseChatPaneTasksHost("session-w", cardRow);
    expect(tasksHostOf("session-w")).toBeNull();
  });
});
