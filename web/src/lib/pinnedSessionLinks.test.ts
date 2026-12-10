// Pins above a session's composer: kept per session for the signed-in user, in pin order,
// capped without dropping older pins, and validated so stored junk never renders.

import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";

const state = vi.hoisted(() => ({ user: "user-1" as string | null }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => state.user,
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server.example.com",
}));

import {
  MAX_PINNED_SESSION_LINKS,
  parsePinnableUrl,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
  unpinSessionLink,
  usePinnedSessionLinks,
  type PinnedSessionLink,
} from "./pinnedSessionLinks";

const url = (target: string, label = target): PinnedSessionLink => ({ kind: "url", target, label });

afterEach(() => {
  resetPinnedSessionLinksForTests();
  state.user = "user-1";
  window.localStorage.clear();
});

describe("pinned session links", () => {
  it("keeps pins per session in pin order and drops an unpinned one", () => {
    const { result } = renderHook(() => usePinnedSessionLinks("session-a"));
    act(() => {
      pinSessionLink("session-a", url("http://localhost:3004/", "dashboard"));
      pinSessionLink("session-a", { kind: "file", target: "/ws/plan.md", label: "plan.md" });
      pinSessionLink("session-b", url("https://example.com/"));
    });
    expect(result.current.map((pin) => pin.label)).toEqual(["dashboard", "plan.md"]);

    act(() => unpinSessionLink("session-a", url("http://localhost:3004/")));
    expect(result.current.map((pin) => pin.label)).toEqual(["plan.md"]);
  });

  it("refuses a pin past the cap instead of dropping an older one", () => {
    for (let index = 0; index < MAX_PINNED_SESSION_LINKS; index++) {
      expect(pinSessionLink("s", url(`https://example.com/${index}`))).toBe("pinned");
    }
    expect(pinSessionLink("s", url("https://example.com/extra"))).toBe("full");
    // Pinning one already there is still fine.
    expect(pinSessionLink("s", url("https://example.com/0"))).toBe("pinned");
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    expect(result.current[0].target).toBe("https://example.com/0");
    expect(result.current).toHaveLength(MAX_PINNED_SESSION_LINKS);
  });

  it("keeps nothing without a signed-in user and hides another user's pins", () => {
    state.user = null;
    expect(pinSessionLink("s", url("https://example.com/"))).toBe("unavailable");
    state.user = "user-1";
    pinSessionLink("s", url("https://example.com/"));
    state.user = "user-2";
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    expect(result.current).toEqual([]);
  });

  it("says a pin wasn't kept when browser storage refuses it", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    try {
      expect(pinSessionLink("s", url("https://example.com/"))).toBe("unsaved");
    } finally {
      setItem.mockRestore();
    }
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    expect(result.current).toEqual([]);
  });

  it("rejects a url pin that isn't a normalized web address or is too long to keep", () => {
    expect(pinSessionLink("s", url("javascript:alert(1)"))).toBe("invalid");
    expect(pinSessionLink("s", url("https://example.com"))).toBe("invalid");
    expect(pinSessionLink("s", url(`https://example.com/${"a".repeat(2048)}`))).toBe("invalid");
  });
});

describe("parsePinnableUrl", () => {
  it.each([
    ["localhost:3000", "http://localhost:3000/"],
    ["127.0.0.1:8080/app", "http://127.0.0.1:8080/app"],
    ["0.0.0.0:3004", "http://localhost:3004/"],
    ["app.localhost:5173", "http://app.localhost:5173/"],
    ["127.0.1.1:9000", "http://127.0.1.1:9000/"],
    ["example.com/dashboard", "https://example.com/dashboard"],
    ["  https://example.com/a?b=1 ", "https://example.com/a?b=1"],
  ])("reads %s as %s", (input, expected) => {
    expect(parsePinnableUrl(input)?.href).toBe(expected);
  });

  it.each([
    "",
    "dashboard",
    "dashboard:8080",
    "two words.com",
    "ftp://example.com",
    "javascript:alert(1)",
  ])("rejects %j", (input) => {
    expect(parsePinnableUrl(input)).toBeNull();
  });
});
