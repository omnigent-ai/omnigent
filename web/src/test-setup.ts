import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import type * as ReactVirtualModule from "@tanstack/react-virtual";
import { afterEach, vi } from "vitest";

import type * as GitHubPollFocusModule from "@/lib/githubPollFocus";
import type * as GitHubPollIdleModule from "@/lib/githubPollIdle";
import { abortInFlightXhrs, FetchBackedXhr, sentXhrs } from "@/test/fetchBackedXhr";

// The actual modules, so a file that mocks one keeps its mock and the real one still resets.
// Loaded once here, so the reset below never waits between tests.
const pollFocus = await vi.importActual<typeof GitHubPollFocusModule>("@/lib/githubPollFocus");
const pollIdle = await vi.importActual<typeof GitHubPollIdleModule>("@/lib/githubPollIdle");

// jsdom keeps the sheet of a style whose ancestor was removed, and every style lookup reads it.
function dropRemovedStyles() {
  if (typeof document === "undefined") return;
  for (const sheet of document.styleSheets) {
    if (sheet.ownerNode?.isConnected) continue;
    while (sheet.cssRules.length > 0) sheet.deleteRule(0);
  }
}

// Each test starts with a fresh window-focus pause and idle clock; both count from first use,
// and jsdom's window is never focused. Unmount first, so a component's pending frame can't
// fire against what a test tore down, and wait for nothing, so no other timer fires either.
afterEach(() => {
  cleanup();
  dropRemovedStyles();
  pollFocus.resetGitHubPollFocusForTests();
  pollIdle.resetGitHubPollIdleForTests();
});

// Tooltip surfaces intentionally wait 1s; leave enough margin for async queries
// to observe them without racing Testing Library's matching default timeout.
configure({ asyncUtilTimeout: 2000 });

// Node 25+ predefines localStorage (as undefined) and sessionStorage on
// globalThis, and vitest keeps pre-existing globals, so jsdom's storages never
// reach tests. Re-expose them; vitest rewrites defaultView, hence the getter.
// Files that run in the node environment have no document.
const jsdomWindow = (
  typeof Document === "undefined"
    ? null
    : Object.getOwnPropertyDescriptor(Document.prototype, "defaultView")?.get?.call(document)
) as (Window & typeof globalThis) | null | undefined;
if (jsdomWindow && jsdomWindow !== globalThis) {
  for (const name of ["localStorage", "sessionStorage"] as const) {
    let current: Storage = jsdomWindow[name];
    Object.defineProperty(globalThis, name, {
      configurable: true,
      enumerable: true,
      get: () => current,
      set: (value: Storage) => {
        current = value;
      },
    });
  }
}

// The @lobehub icon packages have broken nested-module resolution
// under vitest; stub presentational glyphs so component modules that
// import them can still load in tests. (The Antigravity glyph additionally
// drags in @lobehub/fluent-emoji → @emoji-mart/data, whose JSON modules need
// an import attribute Node refuses under vitest — so it must be stubbed too.)
vi.mock("@/components/icons/ClaudeIcon", () => ({
  ClaudeIcon: () => null,
}));
vi.mock("@/components/icons/CodexIcon", () => ({
  CodexIcon: () => null,
}));
vi.mock("@/components/icons/OpenCodeIcon", () => ({
  OpenCodeIcon: () => null,
}));
vi.mock("@/components/icons/CursorIcon", () => ({
  CursorIcon: () => null,
}));
vi.mock("@/components/icons/GooseIcon", () => ({
  GooseIcon: () => null,
}));
vi.mock("@/components/icons/KiroIcon", () => ({
  KiroIcon: () => null,
}));
vi.mock("@/components/icons/AntigravityIcon", () => ({
  AntigravityIcon: () => null,
}));

// Radix UI primitives (DropdownMenu, etc.) call these pointer-capture and
// scroll APIs that jsdom doesn't implement. Stub them so component tests
// that open a Radix menu don't throw. No-ops are sufficient — the tests
// assert on the resulting DOM, not on capture/scroll side effects.
// Files that run in the node environment have no DOM to patch.
if (typeof Element !== "undefined") {
  if (!Element.prototype.hasPointerCapture) {
    Element.prototype.hasPointerCapture = () => false;
  }
  if (!Element.prototype.setPointerCapture) {
    Element.prototype.setPointerCapture = () => {};
  }
  if (!Element.prototype.releasePointerCapture) {
    Element.prototype.releasePointerCapture = () => {};
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
}

// jsdom has no layout. CodeMirror measures its text through Range.getClientRects, so an
// empty list lets it measure without a rect. Tests that need a rect stub it themselves.
if (typeof Range !== "undefined") {
  if (typeof Range.prototype.getClientRects !== "function") {
    Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  }
}

// jsdom doesn't implement IntersectionObserver (used by the sidebar's
// infinite-scroll sentinel). A no-op stub is enough — tests that need to drive
// auto-loading can override the global with their own controllable mock.
if (!("IntersectionObserver" in globalThis)) {
  class MockIntersectionObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return [];
    }
    root = null;
    rootMargin = "";
    thresholds = [];
  }
  Object.defineProperty(globalThis, "IntersectionObserver", {
    writable: true,
    configurable: true,
    value: MockIntersectionObserver,
  });
}

// cmdk (the command-palette primitive) constructs a ResizeObserver on mount,
// which jsdom doesn't implement. A no-op stub lets command-palette/selector
// component tests render without throwing.
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  };
}

// jsdom does no layout, so the real virtualizer renders no rows. This pass-through
// renders every item and exposes the superset of handles its consumers read.
// Tests of the windowing itself `vi.unmock` it and stub element sizes.
const ROW = 200;
vi.mock("@tanstack/react-virtual", async (importOriginal) => ({
  measureElement: (await importOriginal<typeof ReactVirtualModule>()).measureElement,
  useVirtualizer: vi.fn(
    ({ count, getItemKey }: { count: number; getItemKey?: (i: number) => unknown }) => {
      const items = Array.from({ length: count }, (_, index) => ({
        index,
        key: getItemKey ? getItemKey(index) : index,
        start: index * ROW,
        size: ROW,
        end: (index + 1) * ROW,
        lane: 0,
      }));
      return {
        getVirtualItems: () => items,
        getTotalSize: () => count * ROW,
        measure: () => {},
        measureElement: () => {},
        scrollToIndex: () => {},
        getVirtualItemForOffset: (offset: number) =>
          items[Math.max(0, Math.min(Math.floor(offset / ROW), count - 1))],
        getOffsetForIndex: (index: number) => [index * ROW, "start"] as const,
        takeSnapshot: () => items,
        scrollOffset: 0,
        scrollAdjustments: 0,
        scrollDirection: null,
        range: count > 0 ? { startIndex: 0, endIndex: count - 1 } : null,
        // The transcript's prepend hold measures fresh rows itself and reads the
        // raw measurements back; sizes never change under jsdom.
        measurementsCache: items,
        itemSizeCache: new Map(),
        resizeItem: () => {},
      };
    },
  ),
}));

if (typeof window !== "undefined") {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

// Uploads report progress through XMLHttpRequest; route them through the test's fetch mock.
globalThis.XMLHttpRequest = FetchBackedXhr as unknown as typeof XMLHttpRequest;
afterEach(() => {
  abortInFlightXhrs();
  sentXhrs.length = 0;
});
