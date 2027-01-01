import { afterEach, describe, expect, it, vi } from "vitest";
import {
  COMPOSER_SEND_SHORTCUT_STORAGE_KEY,
  DEFAULT_SUBMIT_WITH_MOD_ENTER,
  isComposerAltNewlineKey,
  isComposerInterruptSendKey,
  isComposerSendKey,
  isComposerSteerAllKey,
  parseSubmitWithModEnter,
  readSubmitWithModEnter,
  writeSubmitWithModEnter,
} from "./composerSendShortcutPreferences";

afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("composerSendShortcutPreferences", () => {
  it("enables the alternate behavior only for the exact persisted value", () => {
    expect(parseSubmitWithModEnter("true")).toBe(true);
    expect(parseSubmitWithModEnter("false")).toBe(false);
    expect(parseSubmitWithModEnter("1")).toBe(false);
    expect(parseSubmitWithModEnter(null)).toBe(DEFAULT_SUBMIT_WITH_MOD_ENTER);
  });

  it("round-trips the opt-in and removes the default override", () => {
    writeSubmitWithModEnter(true);
    expect(readSubmitWithModEnter()).toBe(true);

    writeSubmitWithModEnter(false);
    expect(readSubmitWithModEnter()).toBe(false);
    expect(localStorage.getItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY)).toBeNull();
  });

  it("falls back safely when storage cannot be read or written", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("access denied");
    });

    expect(() => writeSubmitWithModEnter(true)).not.toThrow();
    expect(readSubmitWithModEnter()).toBe(DEFAULT_SUBMIT_WITH_MOD_ENTER);
  });
});

describe("isComposerSendKey", () => {
  it("keeps Enter and the legacy modifier chord in default mode", () => {
    expect(isComposerSendKey({ key: "Enter" }, false, false)).toBe(true);
    expect(isComposerSendKey({ key: "Enter", shiftKey: true }, false, false)).toBe(false);
    expect(isComposerSendKey({ key: "Enter", metaKey: true }, false, false)).toBe(true);
    expect(isComposerSendKey({ key: "Enter", ctrlKey: true }, false, false)).toBe(true);
  });

  it("uses Command/Ctrl+Enter only for the alternate shortcut", () => {
    expect(isComposerSendKey({ key: "Enter" }, true, false)).toBe(false);
    expect(isComposerSendKey({ key: "Enter", metaKey: true }, true, false)).toBe(true);
    expect(isComposerSendKey({ key: "Enter", ctrlKey: true }, true, false)).toBe(true);
  });

  it("never submits from composition or modified chords", () => {
    expect(isComposerSendKey({ key: "Enter", metaKey: true, isComposing: true }, true, false)).toBe(
      false,
    );
    expect(isComposerSendKey({ key: "Enter", metaKey: true, shiftKey: true }, true, false)).toBe(
      false,
    );
  });

  it("sends only a hardware Cmd/Ctrl+Enter where plain Enter is a newline", () => {
    // Touch and narrow layouts use the ⌘↵ mapping whatever the setting.
    for (const submitWithModEnter of [false, true]) {
      expect(isComposerSendKey({ key: "Enter" }, submitWithModEnter, true)).toBe(false);
      expect(isComposerSendKey({ key: "Enter", metaKey: true }, submitWithModEnter, true)).toBe(
        true,
      );
      expect(isComposerSendKey({ key: "Enter", ctrlKey: true }, submitWithModEnter, true)).toBe(
        true,
      );
      expect(
        isComposerSendKey(
          { key: "Enter", metaKey: true, shiftKey: true },
          submitWithModEnter,
          true,
        ),
      ).toBe(false);
      expect(
        isComposerSteerAllKey(
          { key: "Enter", metaKey: true, shiftKey: true },
          submitWithModEnter,
          true,
        ),
      ).toBe(true);
      expect(isComposerSteerAllKey({ key: "Enter", ctrlKey: true }, submitWithModEnter, true)).toBe(
        false,
      );
    }
  });
});

describe("isComposerAltNewlineKey", () => {
  it("is Alt/Option+Enter, with or without Shift", () => {
    expect(isComposerAltNewlineKey({ key: "Enter", altKey: true })).toBe(true);
    expect(isComposerAltNewlineKey({ key: "Enter", altKey: true, shiftKey: true })).toBe(true);
    expect(isComposerAltNewlineKey({ key: "Enter" })).toBe(false);
    expect(isComposerAltNewlineKey({ key: "Enter", shiftKey: true })).toBe(false);
    expect(isComposerAltNewlineKey({ key: "a", altKey: true })).toBe(false);
  });

  it("leaves Ctrl/Cmd chords (including AltGr) and composition alone", () => {
    expect(isComposerAltNewlineKey({ key: "Enter", altKey: true, ctrlKey: true })).toBe(false);
    expect(isComposerAltNewlineKey({ key: "Enter", altKey: true, metaKey: true })).toBe(false);
    expect(isComposerAltNewlineKey({ key: "Enter", altKey: true, isComposing: true })).toBe(false);
  });
});

describe("isComposerSteerAllKey", () => {
  it("is Command/Ctrl+Enter in default mode", () => {
    expect(isComposerSteerAllKey({ key: "Enter" }, false, false)).toBe(false);
    expect(isComposerSteerAllKey({ key: "Enter", metaKey: true }, false, false)).toBe(true);
    expect(isComposerSteerAllKey({ key: "Enter", ctrlKey: true }, false, false)).toBe(true);
    expect(
      isComposerSteerAllKey({ key: "Enter", ctrlKey: true, shiftKey: true }, false, false),
    ).toBe(false);
  });

  it("moves to Command/Ctrl+Shift+Enter when Mod+Enter already sends", () => {
    expect(isComposerSteerAllKey({ key: "Enter", metaKey: true }, true, false)).toBe(false);
    expect(
      isComposerSteerAllKey({ key: "Enter", metaKey: true, shiftKey: true }, true, false),
    ).toBe(true);
  });

  it("never fires from composition, Alt chords, or mobile", () => {
    expect(
      isComposerSteerAllKey({ key: "Enter", metaKey: true, isComposing: true }, false, false),
    ).toBe(false);
    expect(isComposerSteerAllKey({ key: "Enter", metaKey: true, altKey: true }, false, false)).toBe(
      false,
    );
    expect(isComposerSteerAllKey({ key: "Enter", metaKey: true }, false, true)).toBe(false);
  });
});

describe("isComposerInterruptSendKey", () => {
  it("is Command/Ctrl+Alt+Enter in either send mode", () => {
    expect(isComposerInterruptSendKey({ key: "Enter", metaKey: true, altKey: true })).toBe(true);
    expect(isComposerInterruptSendKey({ key: "Enter", ctrlKey: true, altKey: true })).toBe(true);
  });

  it("leaves the send, steer-all and newline chords alone", () => {
    expect(isComposerInterruptSendKey({ key: "Enter" })).toBe(false);
    expect(isComposerInterruptSendKey({ key: "Enter", metaKey: true })).toBe(false);
    expect(isComposerInterruptSendKey({ key: "Enter", altKey: true })).toBe(false);
    expect(
      isComposerInterruptSendKey({ key: "Enter", metaKey: true, altKey: true, shiftKey: true }),
    ).toBe(false);
    expect(isComposerAltNewlineKey({ key: "Enter", metaKey: true, altKey: true })).toBe(false);
  });

  it("never fires from composition", () => {
    expect(
      isComposerInterruptSendKey({ key: "Enter", metaKey: true, altKey: true, isComposing: true }),
    ).toBe(false);
  });
});
