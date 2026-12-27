// Pins are kept per session for the signed-in user, in pin order,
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
  isPinned,
  MAX_PINNED_SESSION_LINKS,
  parsePinnableUrl,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
  unpinSessionLink,
  usePinnedSessionLinks,
  type PinnedSessionLink,
} from "./pinnedSessionLinks";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";

const url = (target: string, label = target): PinnedSessionLink => ({ kind: "url", target, label });

afterEach(() => {
  resetPinnedSessionLinksForTests();
  state.user = "user-1";
  window.localStorage.clear();
});

describe("pinned session links", () => {
  it("matches legacy project file pins only with their own routing key", () => {
    const file = `${window.location.origin}/v1/projects/project/files/file/content`;
    const other = `${window.location.origin}/guide`;
    const keyed = url(`${file}?${SLICE_KEY_PARAM}=project`);
    expect(isPinned([url(file)], keyed)).toBe(true);
    expect(isPinned([keyed], url(file))).toBe(true);
    expect(isPinned([url(file)], url(`${file}?${SLICE_KEY_PARAM}=other`))).toBe(false);
    expect(isPinned([url(other)], url(`${other}?${SLICE_KEY_PARAM}=project`))).toBe(false);

    // The key can come before other parameters; pinning and unpinning still find one pin.
    const download = url(`${file}?download=1`);
    const keyFirst = url(`${file}?${SLICE_KEY_PARAM}=project&download=1`);
    const { result } = renderHook(() => usePinnedSessionLinks("session-a"));
    act(() => {
      pinSessionLink("session-a", download);
      pinSessionLink("session-a", keyFirst);
    });
    expect(result.current.map((pin) => pin.target)).toEqual([download.target]);
    act(() => {
      unpinSessionLink("session-a", keyFirst);
    });
    expect(result.current).toEqual([]);
  });

  it.each([
    "/v1/projects/project/files/file/content?download=1",
    "/projects/Example?artifact=file",
  ])("matches a stored keyed pin for %s without rewriting its target", (path) => {
    const cleanLink = url(`${window.location.origin}${path}`);
    const keyedPin = url(`${cleanLink.target}&${SLICE_KEY_PARAM}=project`);
    expect(isPinned([keyedPin], cleanLink)).toBe(true);

    const { result } = renderHook(() => usePinnedSessionLinks("session-a"));
    act(() => {
      expect(pinSessionLink("session-a", keyedPin)).toBe("pinned");
      expect(pinSessionLink("session-a", cleanLink)).toBe("pinned");
    });
    expect(result.current.map((pin) => pin.target)).toEqual([keyedPin.target]);
    act(() => {
      expect(unpinSessionLink("session-a", cleanLink)).toBe("unpinned");
    });
    expect(result.current).toEqual([]);
  });

  it("keeps pins per session in pin order and drops an unpinned one", () => {
    const { result } = renderHook(() => usePinnedSessionLinks("session-a"));
    act(() => {
      pinSessionLink("session-a", url("http://localhost:3004/", "dashboard"));
      pinSessionLink("session-a", url("https://example.com/plan", "plan"));
      pinSessionLink("session-b", url("https://example.com/"));
    });
    expect(result.current.map((pin) => pin.label)).toEqual(["dashboard", "plan"]);

    act(() => unpinSessionLink("session-a", url("http://localhost:3004/")));
    expect(result.current.map((pin) => pin.label)).toEqual(["plan"]);
  });

  it("refreshes pins after another window writes to storage", () => {
    pinSessionLink("s", url("https://example.com/first"));
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    const key = Array.from({ length: localStorage.length }, (_, index) =>
      localStorage.key(index),
    ).find((candidate) => candidate?.startsWith("omnigent:pinned-session-links:"));
    expect(key).toBeTruthy();
    act(() => {
      localStorage.setItem(
        key!,
        JSON.stringify({ usedAt: Date.now(), pins: [url("https://example.com/second")] }),
      );
      window.dispatchEvent(new StorageEvent("storage", { key, storageArea: localStorage }));
    });
    expect(result.current.map((pin) => pin.target)).toEqual(["https://example.com/second"]);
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

  it("says a pin or unpin wasn't kept when browser storage refuses it", () => {
    const refuseStorage = () =>
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
    let setItem = refuseStorage();
    try {
      expect(pinSessionLink("s", url("https://example.com/"))).toBe("unsaved");
    } finally {
      setItem.mockRestore();
    }
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    expect(result.current).toEqual([]);

    act(() => {
      pinSessionLink("s", url("https://example.com/"));
      pinSessionLink("s", url("https://example.com/kept"));
    });
    setItem = refuseStorage();
    try {
      expect(unpinSessionLink("s", url("https://example.com/"))).toBe("unsaved");
    } finally {
      setItem.mockRestore();
    }
    expect(result.current).toHaveLength(2);
  });

  it("matches a pin by target even when its label changes", () => {
    pinSessionLink("s", url("https://example.com/", "first"));
    expect(pinSessionLink("s", url("https://example.com/", "second"))).toBe("pinned");
    const { result } = renderHook(() => usePinnedSessionLinks("s"));
    expect(result.current).toHaveLength(1);
    act(() => void unpinSessionLink("s", url("https://example.com/", "second")));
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
    ["192.168.1.5:5173", "http://192.168.1.5:5173/"],
    ["[::1]:3000", "http://[::1]:3000/"],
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
    "mailto:me@example.com",
    "admin:secret@intranet.example.com",
    "https://admin:secret@example.com/",
  ])("rejects %j", (input) => {
    expect(parsePinnableUrl(input)).toBeNull();
  });
});
