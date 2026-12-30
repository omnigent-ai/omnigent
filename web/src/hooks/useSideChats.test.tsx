import { act, cleanup, renderHook } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  readSessionWorkspaceState,
  SESSION_WORKSPACE_STATE_KEY,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import * as identity from "@/lib/identity";
import { readSideChatNames, sideChatNamesKey } from "@/lib/sideChatNames";
import { subagentTabId } from "@/lib/subagentTabs";
import { useSideChats } from "./useSideChats";

type SideChatsHook = ReturnType<typeof useSideChats>;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("side-chat soft tabs", () => {
  it("opens an empty pending tab, then rekeys it in place to the real child", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    let pendingId = "";
    act(() => {
      pendingId = result.current.openPending();
    });
    expect(pendingId.startsWith("pending:")).toBe(true);
    expect(result.current.tabs).toEqual([pendingId]);
    expect(result.current.selected).toBe(pendingId);
    // Rekey preserves position + selection (no disappear/reappear).
    act(() => result.current.rekey(pendingId, "conv_real"));
    expect(result.current.tabs).toEqual(["conv_real"]);
    expect(result.current.selected).toBe("conv_real");
  });

  it("rekey keeps a pending tab's slot among siblings", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    let pendingId = "";
    act(() => result.current.open("conv_first"));
    act(() => {
      pendingId = result.current.openPending();
    });
    act(() => result.current.open("conv_third"));
    // pending is the middle tab; rekey it and it stays middle.
    act(() => result.current.rekey(pendingId, "conv_second"));
    expect(result.current.tabs).toEqual(["conv_first", "conv_second", "conv_third"]);
  });

  it("rekey to an already-open id drops the pending tab", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    let pendingId = "";
    act(() => result.current.open("conv_real"));
    act(() => {
      pendingId = result.current.openPending();
    });
    expect(result.current.tabs).toEqual(["conv_real", pendingId]);
    act(() => result.current.rekey(pendingId, "conv_real"));
    expect(result.current.tabs).toEqual(["conv_real"]);
    expect(result.current.selected).toBe("conv_real");
  });

  it("opens child ids as tabs, selecting each, and is idempotent", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    expect(result.current.tabs).toEqual([]);
    act(() => result.current.open("conv_side1"));
    expect(result.current.tabs).toEqual(["conv_side1"]);
    expect(result.current.selected).toBe("conv_side1");
    act(() => result.current.open("conv_side2"));
    expect(result.current.tabs).toEqual(["conv_side1", "conv_side2"]);
    expect(result.current.selected).toBe("conv_side2");
    // Re-opening an existing child re-selects it without duplicating the tab
    // (a create both returns the id and fires a session_created).
    act(() => result.current.open("conv_side1"));
    expect(result.current.tabs).toEqual(["conv_side1", "conv_side2"]);
    expect(result.current.selected).toBe("conv_side1");
  });

  it("reloads its own tabs when the parent conversation changes without a remount", () => {
    // WorkspacePanel isn't keyed by conversationId, so navigating between
    // conversations re-renders the same hook instance with a new id — the tabs
    // must follow, not linger from the previous conversation.
    writeSessionWorkspaceState("session-a", {
      openSideChats: ["conv_a1"],
      selectedSideChatId: "conv_a1",
    });
    writeSessionWorkspaceState("session-b", {
      openSideChats: ["conv_b1"],
      selectedSideChatId: "conv_b1",
    });
    // Every committed selection, so the switch can't commit session-a's tabs first.
    const committed: (string | null)[] = [];
    const { result, rerender } = renderHook(
      ({ id }) => {
        const sideChats = useSideChats(id);
        useLayoutEffect(() => {
          committed.push(sideChats.selected);
        });
        return sideChats;
      },
      { initialProps: { id: "session-a" } },
    );
    expect(result.current.tabs).toEqual(["conv_a1"]);
    rerender({ id: "session-b" });
    expect(result.current.tabs).toEqual(["conv_b1"]);
    expect(result.current.selected).toBe("conv_b1");
    expect(committed).toEqual(["conv_a1", "conv_b1"]);
  });

  it("persists tabs and selection across remount, isolated per session", () => {
    const first = renderHook(() => useSideChats("session-a"));
    act(() => first.result.current.open("conv_a1"));
    act(() => first.result.current.open("conv_a2"));
    first.unmount();

    const restored = renderHook(() => useSideChats("session-a"));
    expect(restored.result.current.tabs).toEqual(["conv_a1", "conv_a2"]);
    expect(restored.result.current.selected).toBe("conv_a2");
    expect(readSessionWorkspaceState("session-a")).toEqual({
      openSideChats: ["conv_a1", "conv_a2"],
      selectedSideChatId: "conv_a2",
    });

    const other = renderHook(() => useSideChats("session-b"));
    expect(other.result.current.tabs).toEqual([]);
  });

  it("closes the target tab and selects a neighbor, then clears", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_1"));
    act(() => result.current.open("conv_2"));
    act(() => result.current.close("conv_2"));
    expect(result.current.tabs).toEqual(["conv_1"]);
    expect(result.current.selected).toBe("conv_1");
    act(() => result.current.close("conv_1"));
    expect(result.current.tabs).toEqual([]);
    expect(result.current.selected).toBeNull();
  });

  it("keeps the selection when closing a background tab", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_1"));
    act(() => result.current.open("conv_2"));
    // conv_2 is selected; closing the background conv_1 leaves it selected.
    act(() => result.current.close("conv_1"));
    expect(result.current.tabs).toEqual(["conv_2"]);
    expect(result.current.selected).toBe("conv_2");
  });

  it("adds remote chats without duplicates or reopening locally closed tabs", () => {
    const first = renderHook(() => useSideChats("session-a"));
    act(() => first.result.current.open("local"));
    act(() => first.result.current.open(subagentTabId("native")));
    act(() => first.result.current.select("local"));
    act(() => first.result.current.restore(["remote", "local", "native"]));
    expect(first.result.current.tabs).toEqual(["local", "remote", subagentTabId("native")]);
    expect(first.result.current.selected).toBe("local");
    act(() => first.result.current.close("remote"));
    act(() => first.result.current.close(subagentTabId("native")));
    first.unmount();

    const restored = renderHook(() => useSideChats("session-a"));
    act(() => restored.result.current.restore(["remote", "new-remote", "native"]));
    expect(restored.result.current.tabs).toEqual(["local", "new-remote"]);
    expect(restored.result.current.selected).toBe("local");
    act(() => restored.result.current.open("remote"));
    expect(readSessionWorkspaceState("session-a").closedSideChats).toEqual(["native"]);
    restored.unmount();

    localStorage.clear();
    const otherDevice = renderHook(() => useSideChats("session-a"));
    act(() => otherDevice.result.current.restore(["remote"]));
    expect(otherDevice.result.current.tabs).toEqual(["remote"]);
    expect(otherDevice.result.current.selected).toBe("remote");
  });

  it("keeps existing tabs when discovery would exceed the stored tab limit", () => {
    const local = Array.from({ length: 19 }, (_, i) => `local-${i}`);
    writeSessionWorkspaceState("session-a", { openSideChats: local, selectedSideChatId: local[0] });
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.restore(["remote-1", "remote-2"]));
    expect(result.current.tabs).toEqual([...local, "remote-1"]);
    expect(readSessionWorkspaceState("session-a").openSideChats).toEqual(result.current.tabs);
    expect(result.current.selected).toBe(local[0]);
  });

  it("names a tab, keeps the name through rekey and reload, and forgets it on close", () => {
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
    const { result, unmount } = renderHook(() => useSideChats("session-a"));
    let pendingId = "";
    act(() => {
      pendingId = result.current.openPending();
    });
    act(() => result.current.rename(pendingId, "  Auth bug  "));
    expect(result.current.names).toEqual({ [pendingId]: "Auth bug" });
    // An id that isn't an open side-chat tab takes no name.
    act(() => result.current.rename("conv_unknown", "Ignored"));
    expect(result.current.names).toEqual({ [pendingId]: "Auth bug" });
    act(() => result.current.rekey(pendingId, "conv_real"));
    expect(result.current.names).toEqual({ conv_real: "Auth bug" });

    // An older client rewriting the whole workspace store from its own copy keeps the name.
    localStorage.setItem(
      SESSION_WORKSPACE_STATE_KEY,
      JSON.stringify([{ id: "session-a", state: { openSideChats: ["conv_real"] } }]),
    );

    unmount();
    const reloaded = renderHook(() => useSideChats("session-a")).result;
    expect(reloaded.current.names).toEqual({ conv_real: "Auth bug" });
    // A blank name restores the numbered label.
    act(() => reloaded.current.rename("conv_real", "   "));
    expect(reloaded.current.names).toEqual({});
    act(() => reloaded.current.rename("conv_real", "Deploy"));
    act(() => reloaded.current.close("conv_real"));
    expect(reloaded.current.names).toEqual({});
    expect(readSideChatNames("user_a", "session-a")).toEqual({});
  });

  it.each(["unchanged", "cleared", "closed", "renamed", "destination closed"])(
    "rekeying onto an open tab moves the name only if that tab has none (%s)",
    (otherWindowChange) => {
      vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      writeSessionWorkspaceState("session-a", { openSideChats: ["conv_unnamed", "conv_named"] });
      const { result } = renderHook(() => useSideChats("session-a"));
      act(() => result.current.rename("conv_named", "Kept"));
      const pendingIds: string[] = [];
      act(() => {
        pendingIds.push(result.current.openPending(), result.current.openPending());
      });
      act(() => result.current.rename(pendingIds[0], "Moved"));
      act(() => result.current.rename(pendingIds[1], "Dropped"));
      const other = renderHook(() => useSideChats("session-a")).result;
      for (const pendingId of pendingIds) {
        if (otherWindowChange === "cleared") act(() => other.current.rename(pendingId, ""));
        if (otherWindowChange === "closed") act(() => other.current.close(pendingId));
        if (otherWindowChange === "renamed") act(() => other.current.rename(pendingId, "Fresh"));
      }
      if (otherWindowChange === "destination closed") {
        act(() => other.current.close("conv_unnamed"));
        act(() => other.current.close("conv_named"));
      }

      act(() => result.current.rekey(pendingIds[0], "conv_unnamed"));
      act(() => result.current.rekey(pendingIds[1], "conv_named"));
      const expectedNames =
        otherWindowChange === "cleared" || otherWindowChange === "closed"
          ? { conv_named: "Kept" }
          : otherWindowChange === "destination closed"
            ? { conv_unnamed: "Moved", conv_named: "Dropped" }
            : {
                conv_unnamed: otherWindowChange === "renamed" ? "Fresh" : "Moved",
                conv_named: "Kept",
              };
      expect(result.current.tabs).toEqual(["conv_unnamed", "conv_named"]);
      expect(result.current.names).toEqual(expectedNames);
      expect(readSideChatNames("user_a", "session-a")).toEqual(expectedNames);
    },
  );

  it("refreshes names without remounting when accounts change or sign out", () => {
    const userId = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
    writeSessionWorkspaceState("session-a", { openSideChats: ["conv_1"] });
    const { result, rerender } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.rename("conv_1", "Mine"));
    const renameFirstAccount = result.current.rename;

    userId.mockReturnValue("user_b");
    rerender();
    expect(result.current.names).toEqual({});
    act(() => result.current.rename("conv_1", "Theirs"));
    act(() => renameFirstAccount("conv_1", "Stale"));
    expect(result.current.names).toEqual({ conv_1: "Theirs" });
    expect(readSideChatNames("user_b", "session-a")).toEqual({ conv_1: "Theirs" });

    userId.mockReturnValue("user_a");
    rerender();
    expect(result.current.names).toEqual({ conv_1: "Mine" });
    userId.mockReturnValue(null);
    rerender();
    expect(result.current.canRename).toBe(false);
    act(() => result.current.rename("conv_1", "Nobody's"));
    expect(result.current.names).toEqual({});
    expect(result.current.tabs).toEqual(["conv_1"]);
    expect(readSideChatNames("user_a", "session-a")).toEqual({ conv_1: "Mine" });
  });

  it.each(["mounted", "unmounted", "another parent"])(
    "keeps a later name when creation captured before identity resolves finishes (%s)",
    (lifecycle) => {
      const userId = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
      const hook = renderHook(({ id }) => useSideChats(id), { initialProps: { id: "session-a" } });
      let pendingId = "";
      act(() => {
        pendingId = hook.result.current.openPending();
      });
      const finishCreation = hook.result.current.rekey;
      userId.mockReturnValue("user_a");
      hook.rerender({ id: "session-a" });
      act(() => hook.result.current.rename(pendingId, "Research"));
      if (lifecycle === "unmounted") hook.unmount();
      if (lifecycle === "another parent") {
        hook.rerender({ id: "session-b" });
        act(() => hook.result.current.open("conv_other"));
      }
      act(() => finishCreation(pendingId, "conv_real"));
      if (lifecycle === "another parent") {
        expect(hook.result.current.tabs).toEqual(["conv_other"]);
      }
      const current = lifecycle === "mounted" ? hook : renderHook(() => useSideChats("session-a"));
      act(() => current.result.current.open("conv_real"));
      expect(current.result.current.names).toEqual({ conv_real: "Research" });
      expect(readSideChatNames("user_a", "session-a")).toEqual({ conv_real: "Research" });
    },
  );

  it.each([
    { nextUser: "user_b", queuedRenames: 1 },
    { nextUser: "user_b", queuedRenames: 55 },
    { nextUser: null, queuedRenames: 1 },
  ])(
    "keeps delayed creation names private after $queuedRenames queued renames and switching to $nextUser",
    ({ nextUser, queuedRenames }) => {
      const userId = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      const { result, rerender } = renderHook(() => useSideChats("session-a"));
      let pendingId = "";
      act(() => {
        pendingId = result.current.openPending();
      });
      const finishCreation = result.current.rekey;
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
      for (let renameIndex = 0; renameIndex < queuedRenames; renameIndex += 1) {
        act(() => result.current.rename(pendingId, `Private ${renameIndex}`));
      }
      setItem.mockRestore();
      userId.mockReturnValue(nextUser);
      rerender();
      expect(result.current.names).toEqual({});
      if (nextUser !== null) act(() => result.current.rename(pendingId, "Current account"));
      act(() => finishCreation(pendingId, "conv_real"));
      act(() => result.current.open("conv_real"));
      const expected = nextUser === null ? {} : { conv_real: "Current account" };
      expect(result.current.names).toEqual(expected);
      expect(readSideChatNames(nextUser, "session-a")).toEqual(expected);
    },
  );

  it("select changes the active tab and can clear it", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_1"));
    act(() => result.current.open("conv_2"));
    act(() => result.current.select("conv_1"));
    expect(result.current.selected).toBe("conv_1");
    act(() => result.current.select(null));
    expect(result.current.selected).toBeNull();
    // Tabs are untouched by selection changes.
    expect(result.current.tabs).toEqual(["conv_1", "conv_2"]);
  });
});

describe("sub-agent tabs", () => {
  const subagentTab = subagentTabId("conv_child");

  it("restore after a reload, after the side chats, with the selection", () => {
    const first = renderHook(() => useSideChats("session-a"));
    act(() => first.result.current.open(subagentTab));
    act(() => first.result.current.open("conv_a"));
    act(() => first.result.current.select(subagentTab));
    first.unmount();

    const reloaded = renderHook(() => useSideChats("session-a"));
    expect(reloaded.result.current.tabs).toEqual(["conv_a", subagentTab]);
    expect(reloaded.result.current.selected).toBe(subagentTab);
  });

  it("stay out of the side-chat list older clients read", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_a"));
    act(() => result.current.open(subagentTab));
    expect(readSessionWorkspaceState("session-a")).toEqual({
      openSideChats: ["conv_a"],
      openSubagentTabs: [subagentTab],
      selectedSideChatId: subagentTab,
    });

    // Closing a native side chat opened as a sub-agent must also survive discovery.
    act(() => result.current.close(subagentTab));
    expect(readSessionWorkspaceState("session-a")).toEqual({
      openSideChats: ["conv_a"],
      closedSideChats: ["conv_child"],
      selectedSideChatId: "conv_a",
    });
  });

  it.each([
    ["opened", (hook: SideChatsHook) => hook.open("conv_b"), ["conv_a", "conv_b"], [subagentTab]],
    ["closed", (hook: SideChatsHook) => hook.close(subagentTab), ["conv_a"], undefined],
  ])("keep a tab another window %s", (_change, change, sideChats, subagentTabs) => {
    const first = renderHook(() => useSideChats("session-a"));
    act(() => first.result.current.open("conv_a"));
    act(() => first.result.current.open(subagentTab));
    const second = renderHook(() => useSideChats("session-a"));

    act(() => change(second.result.current));
    act(() => first.result.current.select("conv_a"));

    expect(readSessionWorkspaceState("session-a").openSideChats).toEqual(sideChats);
    expect(readSessionWorkspaceState("session-a").openSubagentTabs).toEqual(subagentTabs);
  });

  it("are the only tabs lost when an older client rewrites the store", () => {
    const first = renderHook(() => useSideChats("session-a"));
    act(() => first.result.current.open("conv_a"));
    act(() => first.result.current.open(subagentTab));
    first.unmount();
    // An older client keeps only the fields it knows when it rewrites the store.
    const raw = JSON.parse(localStorage.getItem(SESSION_WORKSPACE_STATE_KEY)!) as {
      id: string;
      state: Record<string, unknown>;
    }[];
    const olderClientStore = raw.map(({ id, state }) => ({
      id,
      state: { openSideChats: state.openSideChats, selectedSideChatId: state.selectedSideChatId },
    }));
    localStorage.setItem(SESSION_WORKSPACE_STATE_KEY, JSON.stringify(olderClientStore));

    const reloaded = renderHook(() => useSideChats("session-a"));
    expect(reloaded.result.current.tabs).toEqual(["conv_a"]);
    expect(reloaded.result.current.selected).toBeNull();
  });

  it("let a pending side chat rekey in place beside them", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open(subagentTab));
    let pendingId = "";
    act(() => {
      pendingId = result.current.openPending();
    });
    act(() => result.current.rekey(pendingId, "conv_real"));
    expect(result.current.tabs).toEqual(["conv_real", subagentTab]);
    expect(result.current.selected).toBe("conv_real");
  });

  it("hand the selection to the strip's left neighbour on close", () => {
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_a"));
    act(() => result.current.open(subagentTab));
    act(() => result.current.close(subagentTab));
    expect(result.current.tabs).toEqual(["conv_a"]);
    expect(result.current.selected).toBe("conv_a");
  });
});

describe("side-chat tabs when storage writes fail", () => {
  it("keeps an unsaved pending tab and its replay when identity resolves in the same mount", () => {
    const userId = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
    const { result, rerender } = renderHook(() => useSideChats("session-a"));
    const write = Storage.prototype.setItem;
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
      this: Storage,
      key,
      value,
    ) {
      if (key === SESSION_WORKSPACE_STATE_KEY)
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      write.call(this, key, value);
    });
    let pendingId = "";
    act(() => {
      pendingId = result.current.openPending();
    });
    userId.mockReturnValue("user_a");
    rerender();
    expect(result.current.tabs).toEqual([pendingId]);
    expect(result.current.selected).toBe(pendingId);
    act(() => result.current.rename(pendingId, "Research"));
    setItem.mockRestore();
    act(() => result.current.open("conv_other"));
    expect(readSessionWorkspaceState("session-a").openSideChats).toEqual([pendingId, "conv_other"]);
    expect(result.current.names).toEqual({ [pendingId]: "Research" });
    expect(readSideChatNames("user_a", "session-a")).toEqual(result.current.names);
  });

  it.each(["cleared", "partial retry"])(
    "recovers a fully failed rekey using only persisted transfer evidence (%s)",
    (retry) => {
      vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      const { result } = renderHook(() => useSideChats("session-a"));
      act(() => result.current.open("conv_real"));
      let pendingId = "";
      act(() => {
        pendingId = result.current.openPending();
      });
      act(() => result.current.rename(pendingId, "Research"));
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
      act(() => result.current.rekey(pendingId, "conv_real"));
      setItem.mockRestore();
      if (retry === "partial retry") {
        const write = Storage.prototype.setItem;
        const nameWrite = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
          this: Storage,
          key,
          value,
        ) {
          if (key === sideChatNamesKey("user_a"))
            throw new DOMException("Quota exceeded", "QuotaExceededError");
          write.call(this, key, value);
        });
        act(() => result.current.open("conv_other"));
        nameWrite.mockRestore();
        act(() => result.current.select("conv_real"));
      } else {
        const other = renderHook(() => useSideChats("session-a")).result;
        act(() => other.current.rename(pendingId, ""));
        act(() => result.current.open("conv_other"));
      }
      const expectedNames = retry === "partial retry" ? { conv_real: "Research" } : {};
      expect(result.current.names).toEqual(expectedNames);
      expect(readSideChatNames("user_a", "session-a")).toEqual(expectedNames);
      expect(result.current.tabs).toEqual(["conv_real", "conv_other"]);
    },
  );

  it.each([SESSION_WORKSPACE_STATE_KEY, sideChatNamesKey("user_a")])(
    "does not replay a rekey onto a destination another window closed (%s)",
    (failedKey) => {
      vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      const { result } = renderHook(() => useSideChats("session-a"));
      act(() => result.current.open("conv_real"));
      let pendingId = "";
      act(() => {
        pendingId = result.current.openPending();
      });
      act(() => result.current.rename(pendingId, "Research"));
      const write = Storage.prototype.setItem;
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
        this: Storage,
        key,
        value,
      ) {
        if (key === failedKey) throw new DOMException("Quota exceeded", "QuotaExceededError");
        write.call(this, key, value);
      });
      act(() => result.current.rekey(pendingId, "conv_real"));
      setItem.mockRestore();
      const other = renderHook(() => useSideChats("session-a")).result;
      act(() => other.current.close("conv_real"));
      act(() => result.current.open("conv_other"));
      expect(result.current.tabs).not.toContain("conv_real");
      expect(result.current.names).toEqual({});
      expect(readSideChatNames("user_a", "session-a")).toEqual({});
      expect(readSessionWorkspaceState("session-a").closedSideChats).toContain("conv_real");
    },
  );

  it.each([
    [SESSION_WORKSPACE_STATE_KEY, "none"],
    [sideChatNamesKey("user_a"), "none"],
    [sideChatNamesKey("user_a"), "reset"],
    [SESSION_WORKSPACE_STATE_KEY, "sibling"],
    [sideChatNamesKey("user_a"), "sibling"],
    [sideChatNamesKey("user_a"), "close then reopen"],
    [sideChatNamesKey("user_a"), "other session"],
  ] as const)(
    "keep a pending tab's name when only %s refuses a rekey write (%s)",
    (failedKey, concurrentChange) => {
      vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
      const { result, unmount } = renderHook(() => useSideChats("session-a"));
      let pendingId = "";
      act(() => {
        pendingId = result.current.openPending();
      });
      act(() => result.current.rename(pendingId, "Research"));
      const write = Storage.prototype.setItem;
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
        this: Storage,
        key,
        value,
      ) {
        if (key === failedKey) throw new DOMException("Quota exceeded", "QuotaExceededError");
        write.call(this, key, value);
      });
      act(() => result.current.rekey(pendingId, "conv_real"));
      expect(result.current.names).toEqual({ conv_real: "Research" });
      setItem.mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
      act(() => result.current.select("conv_real"));
      expect(result.current.names).toEqual({ conv_real: "Research" });
      setItem.mockRestore();

      const other = renderHook(() => useSideChats("session-a")).result;
      if (concurrentChange === "reset") {
        act(() => other.current.rename("conv_real", "Fresh"));
        act(() => other.current.rename("conv_real", ""));
      } else if (concurrentChange === "sibling") {
        act(() => other.current.open("conv_other"));
        act(() => other.current.rename("conv_other", "Notes"));
      } else if (concurrentChange === "close then reopen") {
        act(() => other.current.close("conv_real"));
        act(() => other.current.open("conv_real"));
      } else if (concurrentChange === "other session") {
        const anotherSession = renderHook(() => useSideChats("session-b")).result;
        act(() => anotherSession.current.open("conv_other_parent"));
        act(() => anotherSession.current.rename("conv_other_parent", "Other session"));
      }
      act(() => result.current.select("conv_real"));
      const keepsName = concurrentChange === "none" || concurrentChange === "other session";
      const expectedNames = {
        ...(keepsName ? { conv_real: "Research" } : {}),
        ...(concurrentChange === "sibling" ? { conv_other: "Notes" } : {}),
      };
      expect(result.current.names).toEqual(expectedNames);
      expect(readSideChatNames("user_a", "session-a")).toEqual(expectedNames);
      const reloaded = renderHook(() => useSideChats("session-a"));
      expect(reloaded.result.current.names).toEqual(expectedNames);
      act(() => other.current.rename("conv_real", "Fresh"));
      act(() => result.current.select("conv_real"));
      expect(result.current.names.conv_real).toBe("Fresh");
      act(() => other.current.rename("conv_real", ""));
      act(() => result.current.select("conv_real"));
      expect(result.current.names).not.toHaveProperty("conv_real");
      expect(readSideChatNames("user_a", "session-a")).not.toHaveProperty("conv_real");
      unmount();
    },
  );

  it("does not write unchanged names on selection or replay a skipped names write", () => {
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user_a");
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_real"));
    act(() => result.current.rename("conv_real", "Research"));
    const write = Storage.prototype.setItem;
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
      this: Storage,
      key,
      value,
    ) {
      if (key === sideChatNamesKey("user_a"))
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      write.call(this, key, value);
    });
    act(() => result.current.select(null));
    expect(setItem.mock.calls.filter(([key]) => key === sideChatNamesKey("user_a"))).toHaveLength(
      0,
    );
    setItem.mockRestore();
    const other = renderHook(() => useSideChats("session-a")).result;
    act(() => other.current.rename("conv_real", ""));
    act(() => result.current.select("conv_real"));
    expect(result.current.names).toEqual({});
    expect(readSideChatNames("user_a", "session-a")).toEqual({});
  });

  it("keep one chat's unsaved changes out of the next chat", () => {
    const hook = renderHook(({ id }) => useSideChats(id), { initialProps: { id: "session-a" } });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    act(() => hook.result.current.open("conv_unsaved"));
    setItem.mockRestore();

    hook.rerender({ id: "session-b" });
    act(() => hook.result.current.open("conv_b"));

    expect(hook.result.current.tabs).toEqual(["conv_b"]);
    expect(readSessionWorkspaceState("session-b").openSideChats).toEqual(["conv_b"]);
    expect(readSessionWorkspaceState("session-a")).toEqual({});
  });

  it.each([
    ["closes a tab", (hook: SideChatsHook) => hook.close("conv_z"), ["conv_x"]],
    ["opens a tab", (hook: SideChatsHook) => hook.open("conv_y"), ["conv_z", "conv_y", "conv_x"]],
  ])(
    "replay an unsaved change on top of what another window then %s",
    (_change, otherWindowChange, sideChats) => {
      const subagentTab = subagentTabId("conv_child");
      const first = renderHook(() => useSideChats("session-a"));
      act(() => first.result.current.open("conv_z"));
      act(() => first.result.current.open(subagentTab));
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
      act(() => first.result.current.open("conv_x"));
      setItem.mockRestore();

      const second = renderHook(() => useSideChats("session-a"));
      act(() => otherWindowChange(second.result.current));
      act(() => first.result.current.select(subagentTab));

      expect(readSessionWorkspaceState("session-a")).toEqual({
        openSideChats: sideChats,
        ...(_change === "closes a tab" ? { closedSideChats: ["conv_z"] } : {}),
        openSubagentTabs: [subagentTab],
        selectedSideChatId: subagentTab,
      });
    },
  );

  it("keep opening, selecting and closing, then save once storage works", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    const subagentTab = subagentTabId("conv_child");
    const { result } = renderHook(() => useSideChats("session-a"));
    act(() => result.current.open("conv_a"));
    act(() => result.current.open(subagentTab));
    act(() => result.current.select("conv_a"));
    act(() => result.current.close(subagentTab));
    expect(result.current.tabs).toEqual(["conv_a"]);
    expect(result.current.selected).toBe("conv_a");

    setItem.mockRestore();
    act(() => result.current.open("conv_b"));
    expect(readSessionWorkspaceState("session-a").openSideChats).toEqual(["conv_a", "conv_b"]);
  });
});
