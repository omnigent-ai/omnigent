// Guards which Sourcegraph URLs count and how a saved one reaches mounted readers.
import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  normalizeSourcegraphUrl,
  SOURCEGRAPH_URL_STORAGE_KEY,
  useSourcegraphUrl,
  writeSourcegraphUrlSetting,
} from "./sourcegraphPreferences";

describe("normalizeSourcegraphUrl", () => {
  it.each([
    ["  https://sourcegraph.example.com/  ", "https://sourcegraph.example.com"],
    ["https://Code.Example.com/sourcegraph/", "https://code.example.com/sourcegraph"],
    ["http://localhost:7080", "http://localhost:7080"],
  ])("keeps %s as %s", (value, expected) => {
    expect(normalizeSourcegraphUrl(value)).toBe(expected);
  });

  it.each([
    "sourcegraph.example.com",
    "javascript:alert(1)",
    "https://user:secret@sourcegraph.example.com",
    "https://sourcegraph.example.com/?q=1",
    "https://sourcegraph.example.com/#top",
  ])("rejects %j", (value) => {
    expect(normalizeSourcegraphUrl(value)).toBeNull();
  });
});

describe("useSourcegraphUrl", () => {
  afterEach(() => localStorage.clear());

  it("follows the saved setting, and a cleared one hides it", () => {
    const { result } = renderHook(() => useSourcegraphUrl());
    expect(result.current).toBeNull();
    act(() => writeSourcegraphUrlSetting("https://sourcegraph.example.com/"));
    expect(result.current).toBe("https://sourcegraph.example.com");
    act(() => writeSourcegraphUrlSetting("not a url"));
    expect(result.current).toBeNull();
    act(() => writeSourcegraphUrlSetting(" "));
    expect(localStorage.getItem(SOURCEGRAPH_URL_STORAGE_KEY)).toBeNull();
    expect(result.current).toBeNull();

    // Another window's change arrives as a storage event.
    act(() => {
      localStorage.setItem(SOURCEGRAPH_URL_STORAGE_KEY, "https://code.example.com");
      window.dispatchEvent(new StorageEvent("storage", { key: SOURCEGRAPH_URL_STORAGE_KEY }));
    });
    expect(result.current).toBe("https://code.example.com");
    act(() => {
      localStorage.removeItem(SOURCEGRAPH_URL_STORAGE_KEY);
      window.dispatchEvent(new StorageEvent("storage", { key: SOURCEGRAPH_URL_STORAGE_KEY }));
    });
    expect(result.current).toBeNull();
  });
});
