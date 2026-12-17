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
  vi.restoreAllMocks();
});

/** Loads the store again, as a page reload does, and returns its remembered modes. */
async function reloadRememberedModes() {
  vi.resetModules();
  const reloaded = await import("./spaceRailTabs");
  return reloaded.useSpaceRailRequest.getState();
}

/** Loads an independent copy of the store, as another browser tab does, on the same storage. */
async function openTab() {
  vi.resetModules();
  return import("./spaceRailTabs");
}

/** Delivers a `storage` event for `key`, as another tab's write would to this one. */
function dispatchStorageEvent(key: string) {
  window.dispatchEvent(new StorageEvent("storage", { key, storageArea: localStorage }));
}

describe("remembered full-screen modes", () => {
  it("opens a space full screen, and a session's space docked, when nothing is remembered", () => {
    expect(spaceOpensFullScreen("space-a")).toBe(true);
    expect(sessionSpaceOpensFullScreen("conv_1", "space-a")).toBe(false);
  });

  it("remembers a space's mode for every session, and survives a reload", async () => {
    rememberSpaceFullScreen("space-a", false);

    expect(spaceOpensFullScreen("space-a")).toBe(false);
    const reloaded = await reloadRememberedModes();
    expect(reloaded.fullScreenBySpace.get("space-a")).toBe(false);
  });

  it("remembers a session's mode for one space only, and survives a reload", async () => {
    rememberSpaceFullScreenInSession("conv_1", "space-a", true);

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
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    rememberSpaceFullScreen("space-a", true);
    expect(setItem).toHaveBeenCalledTimes(1);

    rememberSpaceFullScreen("space-a", true);
    expect(setItem).toHaveBeenCalledTimes(1);
  });

  it("forgets the remembered modes, in memory and in storage, with the other requests", () => {
    rememberSpaceFullScreenInSession("conv_1", "space-a", false);
    resetSpaceRailRequests();

    expect(spaceOpensFullScreen("space-a")).toBe(true);
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBeNull();
  });

  it("tracks the space the page's own side panel shows, and clears it", () => {
    setShownSpaceId("space-a");
    expect(useSpaceRailRequest.getState().shownSpaceId).toBe("space-a");
    setShownSpaceId(null);
    expect(useSpaceRailRequest.getState().shownSpaceId).toBeNull();
  });
});

/** Gives the page a Web Locks manager that runs each request after the one before it, as the browser does. */
function installLockManager(): void {
  let queue: Promise<unknown> = Promise.resolve();
  Object.defineProperty(navigator, "locks", {
    configurable: true,
    value: {
      request: (_name: string, callback: () => unknown) => {
        const run = queue.then(() => callback());
        queue = run.catch(() => undefined);
        return run;
      },
    },
  });
}

function removeLockManager(): void {
  Reflect.deleteProperty(navigator, "locks");
}

describe.each([
  ["without Web Locks", false],
  ["with Web Locks", true],
])("saving across tabs, %s", (_label, withLocks) => {
  beforeEach(() => {
    if (withLocks) installLockManager();
  });
  afterEach(removeLockManager);

  it("keeps another tab's write when this tab writes from a copy loaded before it", async () => {
    const firstTab = await openTab();
    const secondTab = await openTab();

    // The second tab writes, and the first tab's storage event has not been delivered yet.
    secondTab.rememberSpaceFullScreen("space-b", false);
    firstTab.rememberSpaceFullScreenInSession("conv_1", "space-a", true);
    await Promise.all([firstTab.whenRememberedModesSaved(), secondTab.whenRememberedModesSaved()]);

    const stored = await reloadRememberedModes();
    expect(stored.fullScreenBySpace.get("space-a")).toBe(true);
    expect(stored.fullScreenBySpace.get("space-b")).toBe(false);
    expect(firstTab.useSpaceRailRequest.getState().fullScreenBySpace.get("space-b")).toBe(false);
  });

  it("saves a choice this tab's copy already holds when another tab stored a different one", async () => {
    const firstTab = await openTab();
    firstTab.rememberSpaceFullScreen("space-a", false);
    await firstTab.whenRememberedModesSaved();
    const secondTab = await openTab();

    // The second tab enters full screen; the first tab hasn't had its storage event yet, so its
    // copy still holds docked when the viewer then chooses docked there.
    secondTab.rememberSpaceFullScreen("space-a", true);
    await secondTab.whenRememberedModesSaved();
    firstTab.rememberSpaceFullScreen("space-a", false);
    await firstTab.whenRememberedModesSaved();

    expect((await reloadRememberedModes()).fullScreenBySpace.get("space-a")).toBe(false);
  });

  it("shows another tab's choices once its storage event is delivered", async () => {
    const firstTab = await openTab();
    const secondTab = await openTab();

    secondTab.rememberSpaceFullScreen("space-b", false);
    expect(
      firstTab.useSpaceRailRequest.getState().fullScreenBySpace.get("space-b"),
    ).toBeUndefined();

    // The storage event follows the write, once the write has landed.
    await secondTab.whenRememberedModesSaved();
    dispatchStorageEvent(SPACE_FULL_SCREEN_STORAGE_KEY);
    expect(firstTab.useSpaceRailRequest.getState().fullScreenBySpace.get("space-b")).toBe(false);
  });

  it("keeps every choice in memory when storage can't be read, and writes them once it can", async () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    const tab = await openTab();

    tab.rememberSpaceFullScreen("space-a", false);
    tab.rememberSpaceFullScreenInSession("conv_1", "space-b", true);

    expect(tab.spaceOpensFullScreen("space-a")).toBe(false);
    expect(tab.sessionSpaceOpensFullScreen("conv_1", "space-b")).toBe(true);
    // Storage that accepts writes again gets the whole of this tab's copy.
    getItem.mockRestore();
    await tab.whenRememberedModesSaved();
    const stored = await reloadRememberedModes();
    expect(stored.fullScreenBySpace.get("space-a")).toBe(false);
    expect(
      stored.fullScreenBySessionSpace.get(sessionSpaceKey("conv_1", "space-b"))?.fullScreen,
    ).toBe(true);
  });

  it("keeps choices storage refused to write, and writes them with the next change it accepts", async () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    const tab = await openTab();

    // Storage reads fine but refuses writes, so the second change must not drop the first.
    tab.rememberSpaceFullScreen("space-a", false);
    tab.rememberSpaceFullScreen("space-b", true);
    await tab.whenRememberedModesSaved();

    expect(tab.spaceOpensFullScreen("space-a")).toBe(false);
    expect(tab.spaceOpensFullScreen("space-b")).toBe(true);
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBeNull();

    setItem.mockRestore();
    tab.rememberSpaceFullScreen("space-c", true);
    await tab.whenRememberedModesSaved();
    const stored = await reloadRememberedModes();
    expect(stored.fullScreenBySpace.get("space-a")).toBe(false);
    expect(stored.fullScreenBySpace.get("space-b")).toBe(true);
    expect(stored.fullScreenBySpace.get("space-c")).toBe(true);
  });
});

describe("saving with Web Locks", () => {
  beforeEach(installLockManager);
  afterEach(removeLockManager);

  it("keeps a tab's write when another tab's write lands between its read and its write", async () => {
    // The first tab's save holds the storage lock. The second tab's change, made while that save
    // reads storage, waits for the lock, so the second write is not lost to the first.
    const firstTab = await openTab();
    const secondTab = await openTab();
    const readItem = Storage.prototype.getItem;
    let interleaved = false;
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (
      this: Storage,
      key: string,
    ) {
      if (!interleaved && key === SPACE_FULL_SCREEN_STORAGE_KEY) {
        interleaved = true;
        secondTab.rememberSpaceFullScreen("space-b", false);
      }
      return readItem.call(this, key);
    });

    firstTab.rememberSpaceFullScreen("space-a", true);
    await firstTab.whenRememberedModesSaved();
    await secondTab.whenRememberedModesSaved();

    expect(interleaved).toBe(true);
    const stored = JSON.parse(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY) ?? "null");
    expect(stored.spaces).toEqual([
      { space: "space-a", fullScreen: true },
      { space: "space-b", fullScreen: false },
    ]);
  });
});

describe("saving without Web Locks", () => {
  it("writes at once when the browser has no Web Locks", async () => {
    removeLockManager();
    const tab = await openTab();

    tab.rememberSpaceFullScreen("space-a", false);

    expect(JSON.parse(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY) ?? "null")).toMatchObject(
      { spaces: [{ space: "space-a", fullScreen: false }] },
    );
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
