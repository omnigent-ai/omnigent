import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearUnsentSends,
  forgetUnsentSend,
  peekQueuedSends,
  peekUnsentSends,
  rememberQueuedSends,
  rememberUnsentSend,
} from "./unsentSends";

const KEY = "omnigent.unsentSends";

beforeEach(() => {
  clearUnsentSends();
});

describe("unsent-send records", () => {
  it("reads the single-record shape a previous build wrote", () => {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ conv_1: { stableId: "s1", text: "old text", authorId: "user_a" } }),
    );

    expect(peekUnsentSends("conv_1")).toEqual([
      { stableId: "s1", text: "old text", authorId: "user_a" },
    ]);
  });

  it("keeps one record per message, and forgetting one leaves the others", () => {
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one", authorId: "user_a" });
    rememberUnsentSend("conv_1", { stableId: "s2", text: "two", authorId: "user_a" });

    forgetUnsentSend("conv_1", "s1");

    expect(peekUnsentSends("conv_1").map((r) => r.text)).toEqual(["two"]);
  });

  it("replaces a message's record when it is remembered again", () => {
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one", authorId: "user_a" });
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one, edited", authorId: "user_a" });

    expect(peekUnsentSends("conv_1").map((r) => r.text)).toEqual(["one, edited"]);
  });

  it("keeps which queued messages have files", () => {
    rememberQueuedSends("conv_1", [
      { stableId: "s1", text: "with a file", authorId: "user_a", hasAttachments: true },
      { stableId: "s2", text: "text only", authorId: "user_a" },
    ]);

    expect(peekQueuedSends("conv_1").map((r) => r.hasAttachments)).toEqual([true, undefined]);
  });
});

describe("unsent-send records in the phone apps", () => {
  afterEach(() => {
    clearUnsentSends();
    delete (window as unknown as { omnigentNative?: unknown }).omnigentNative;
    window.localStorage.clear();
  });

  it.each(["ios", "android"])("keep a queued message across a relaunch of the %s app", (kind) => {
    (window as unknown as { omnigentNative?: unknown }).omnigentNative = { kind };
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "held", authorId: "user_a" }]);
    rememberUnsentSend("conv_1", { stableId: "s2", text: "posting", authorId: "user_a" });

    // A relaunched WebView starts with empty sessionStorage.
    window.sessionStorage.clear();

    expect(peekQueuedSends("conv_1").map((r) => r.text)).toEqual(["held"]);
    expect(peekUnsentSends("conv_1").map((r) => r.text)).toEqual(["posting"]);
  });

  it("moves records an earlier build kept in sessionStorage", () => {
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "held", authorId: "user_a" }]);
    (window as unknown as { omnigentNative?: unknown }).omnigentNative = { kind: "ios" };
    rememberQueuedSends("conv_2", [{ stableId: "s2", text: "newer", authorId: "user_a" }]);

    expect(window.sessionStorage.getItem("omnigent.queuedSends")).toBeNull();
    expect(peekQueuedSends("conv_1").map((r) => r.text)).toEqual(["held"]);
    expect(peekQueuedSends("conv_2").map((r) => r.text)).toEqual(["newer"]);

    rememberQueuedSends("conv_1", []);
    window.sessionStorage.clear();
    expect(peekQueuedSends("conv_1")).toEqual([]);
  });

  it("still offers back an earlier build's records when localStorage can't take them", () => {
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "held", authorId: "user_a" }]);
    (window as unknown as { omnigentNative?: unknown }).omnigentNative = { kind: "ios" };
    rememberUnsentSend("conv_2", { stableId: "s2", text: "posting", authorId: "user_a" });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    try {
      rememberQueuedSends("conv_3", [{ stableId: "s3", text: "other", authorId: "user_a" }]);
      expect(peekQueuedSends("conv_1").map((r) => r.text)).toEqual(["held"]);
      expect(peekUnsentSends("conv_2").map((r) => r.text)).toEqual(["posting"]);
    } finally {
      setItem.mockRestore();
    }

    rememberQueuedSends("conv_1", []);
    expect(peekQueuedSends("conv_1")).toEqual([]);
    expect(window.sessionStorage.getItem("omnigent.queuedSends")).toBeNull();
  });

  it("reads the other store when one is denied", () => {
    (window as unknown as { omnigentNative?: unknown }).omnigentNative = { kind: "ios" };
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "held", authorId: "user_a" }]);
    const denied = vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => {
      throw new DOMException("denied", "SecurityError");
    });
    try {
      expect(peekQueuedSends("conv_1").map((r) => r.text)).toEqual(["held"]);
      delete (window as unknown as { omnigentNative?: unknown }).omnigentNative;
      expect(peekQueuedSends("conv_1")).toEqual([]);
    } finally {
      denied.mockRestore();
    }
  });

  it("keeps a browser tab's records out of localStorage", () => {
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "held", authorId: "user_a" }]);

    expect(window.localStorage.length).toBe(0);
    expect(peekQueuedSends("conv_1").map((r) => r.text)).toEqual(["held"]);
  });
});
