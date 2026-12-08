import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useSavedWrapLines } from "@/hooks/useSavedWrapLines";
import {
  DEFAULT_FILE_VIEW_PREFERENCES,
  readFileViewPreferences,
  resetUnsavedFileViewPreferences,
  useFileViewPreference,
  useStickyScroll,
  writeFileViewPreference,
  writeFileViewPreferences,
  writeStickyScroll,
} from "./fileViewPreferences";

const STORAGE_KEY = "omnigent:file-view-preferences";

afterEach(() => {
  vi.restoreAllMocks();
  resetUnsavedFileViewPreferences();
  localStorage.clear();
});

/** Storage refuses every write from now on, as in private browsing or over quota. */
function refuseStorageWrites() {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("The quota has been exceeded.", "QuotaExceededError");
  });
}

describe("fileViewPreferences", () => {
  it("returns the defaults when nothing is stored", () => {
    // No write has happened — read must fall back to the hardcoded defaults,
    // not throw or return a partial object.
    expect(readFileViewPreferences()).toEqual(DEFAULT_FILE_VIEW_PREFERENCES);
  });

  it("round-trips a written preference", () => {
    writeFileViewPreferences({
      diffActive: true,
      diffLayout: "split",
      previewableViewMode: "source",
      hideWhitespace: true,
      wrapLines: true,
      stickyScroll: false,
    });
    // The exact object written must come back — proves both the write
    // serialized and the read parsed/validated every field correctly.
    expect(readFileViewPreferences()).toEqual({
      diffActive: true,
      diffLayout: "split",
      previewableViewMode: "source",
      hideWhitespace: true,
      wrapLines: true,
      stickyScroll: false,
    });
  });

  it("falls back to defaults on malformed JSON", () => {
    // A non-JSON string in the key must not throw; read swallows the parse
    // error and returns defaults so a corrupt entry can't break the viewer.
    localStorage.setItem(STORAGE_KEY, "}{not json");
    expect(readFileViewPreferences()).toEqual(DEFAULT_FILE_VIEW_PREFERENCES);
  });

  it("falls back to defaults when the stored value is not an object", () => {
    // Valid JSON but the wrong shape (an array / primitive) must be rejected
    // wholesale rather than treated as a preferences record.
    localStorage.setItem(STORAGE_KEY, JSON.stringify(["split"]));
    expect(readFileViewPreferences()).toEqual(DEFAULT_FILE_VIEW_PREFERENCES);
  });

  it("validates each field independently, defaulting only the invalid ones", () => {
    // diffActive is the right type (kept); diffLayout is an unknown string
    // (defaults to "unified"); previewableViewMode is missing (defaults to
    // "editor"). Proves a partial/garbage record still yields sane values for
    // the fields that are valid instead of being discarded entirely.
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ diffActive: true, diffLayout: "sideways", stickyScroll: "off" }),
    );
    expect(readFileViewPreferences()).toEqual({
      diffActive: true,
      diffLayout: "unified",
      previewableViewMode: "editor",
      hideWhitespace: false,
      wrapLines: false,
      // A record saved before sticky scroll existed, or a bad value, keeps it on.
      stickyScroll: true,
    });
  });
});

describe("useFileViewPreference", () => {
  it("follows a change made from any other view, keeping the other preferences", () => {
    writeFileViewPreferences({ ...DEFAULT_FILE_VIEW_PREFERENCES, stickyScroll: false });
    const first = renderHook(() => useFileViewPreference("diffLayout"));
    const second = renderHook(() => useFileViewPreference("diffLayout"));
    expect(first.result.current).toBe("unified");
    act(() => writeFileViewPreference("diffLayout", "split"));
    expect(first.result.current).toBe("split");
    expect(second.result.current).toBe("split");
    expect(readFileViewPreferences()).toMatchObject({ diffLayout: "split", stickyScroll: false });
  });

  it("follows another window's change", () => {
    const { result } = renderHook(() => useFileViewPreference("hideWhitespace"));
    expect(result.current).toBe(false);
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ hideWhitespace: true }));
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: STORAGE_KEY }));
    });
    expect(result.current).toBe(true);
  });
});

describe("a write storage refuses", () => {
  it("still applies to every view until the app reloads", () => {
    const layout = renderHook(() => useFileViewPreference("diffLayout"));
    const wrap = renderHook(() => useSavedWrapLines());
    refuseStorageWrites();
    act(() => writeFileViewPreference("diffLayout", "split"));
    act(() => wrap.result.current[1](true));
    expect(layout.result.current).toBe("split");
    expect(wrap.result.current[0]).toBe(true);
    expect(readFileViewPreferences()).toMatchObject({ diffLayout: "split", wrapLines: true });
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it("gives way to a choice another window stores", () => {
    const { result } = renderHook(() => useFileViewPreference("hideWhitespace"));
    refuseStorageWrites();
    act(() => writeFileViewPreference("hideWhitespace", true));
    expect(result.current).toBe(true);
    vi.restoreAllMocks();
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ hideWhitespace: false }));
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: STORAGE_KEY }));
    });
    expect(result.current).toBe(false);
  });

  it("gives way to a choice another window stored while nothing here was listening", () => {
    const first = renderHook(() => useFileViewPreference("diffLayout"));
    refuseStorageWrites();
    act(() => writeFileViewPreference("diffLayout", "split"));
    expect(first.result.current).toBe("split");
    // Every reader here closes; another window then saves its own choices, unheard.
    first.unmount();
    vi.restoreAllMocks();
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...DEFAULT_FILE_VIEW_PREFERENCES, diffLayout: "unified", wrapLines: true }),
    );
    const reopened = renderHook(() => useFileViewPreference("diffLayout"));
    expect(reopened.result.current).toBe("unified");
    // A later choice here keeps the other window's.
    act(() => writeFileViewPreference("hideWhitespace", true));
    expect(readFileViewPreferences()).toMatchObject({
      diffLayout: "unified",
      wrapLines: true,
      hideWhitespace: true,
    });
  });
});

describe("useStickyScroll", () => {
  it("follows a write on screen and keeps the other preferences", () => {
    writeFileViewPreferences({ ...DEFAULT_FILE_VIEW_PREFERENCES, wrapLines: true });
    const { result } = renderHook(() => useStickyScroll());
    expect(result.current).toBe(true);
    act(() => writeStickyScroll(false));
    expect(result.current).toBe(false);
    expect(readFileViewPreferences()).toMatchObject({ wrapLines: true, stickyScroll: false });
  });

  it("follows another window's change", () => {
    const { result } = renderHook(() => useStickyScroll());
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ stickyScroll: false }));
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: STORAGE_KEY }));
    });
    expect(result.current).toBe(false);
  });
});
