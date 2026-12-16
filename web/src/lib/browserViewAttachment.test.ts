import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  attachBrowserView,
  detachBrowserView,
  detachBrowserViews,
  resetBrowserViewAttachmentForTests,
} from "./browserViewAttachment";

const browserSetActive = vi.fn(async (_viewId: string | null, _options?: { focus: boolean }) => ({
  ok: true,
}));
const calls = () => browserSetActive.mock.calls.map((call) => call[0]);

beforeEach(() => {
  Object.assign(window, { omnigentDesktop: { browserSetActive } });
});

afterEach(() => {
  resetBrowserViewAttachmentForTests();
  browserSetActive.mockClear();
  Reflect.deleteProperty(window, "omnigentDesktop");
});

describe("browser view attachment", () => {
  it("leaves the page showing when another page stops wanting the window", async () => {
    await attachBrowserView("a");
    await attachBrowserView("b");
    await detachBrowserView("a");
    expect(calls()).toEqual(["a", "b"]);
  });

  it("hands the window to the newest page still wanting it when the one showing goes", async () => {
    await attachBrowserView("a");
    await attachBrowserView("b");
    await attachBrowserView("c");
    await detachBrowserView("c");
    expect(calls()).toEqual(["a", "b", "c", "b"]);
    await detachBrowserView("b");
    expect(calls()).toEqual(["a", "b", "c", "b", "a"]);
    await detachBrowserView("a");
    expect(calls().at(-1)).toBeNull();
    // Nothing shows now, so a second detach asks for nothing.
    await detachBrowserView("a");
    expect(calls()).toHaveLength(6);
  });

  it("waits for every page leaving at once, then shows none", async () => {
    await attachBrowserView("a");
    await attachBrowserView("b");
    browserSetActive.mockClear();
    await Promise.all([detachBrowserView("b"), detachBrowserView("a")]);
    expect(calls()).toEqual([null]);
  });

  it("lets a page attaching in the same change keep the window", async () => {
    await attachBrowserView("a");
    await attachBrowserView("b");
    browserSetActive.mockClear();
    const leaving = detachBrowserView("b");
    await attachBrowserView("c");
    await leaving;
    expect(calls()).toEqual(["c"]);
  });

  it("passes focus on with the attach", async () => {
    await attachBrowserView("a", { focus: true });
    expect(browserSetActive).toHaveBeenCalledWith("a", { focus: true });
  });

  it("follows the sidebar's detach of every page and its restore after", async () => {
    await attachBrowserView("other");
    await attachBrowserView("pane");
    await attachBrowserView("sidebar");
    await detachBrowserViews();
    // Nothing shows, so a pane leaving the screen meanwhile asks for nothing.
    await detachBrowserView("pane");
    expect(calls()).toEqual(["other", "pane", "sidebar", null]);

    // The sidebar restores its page. The other page stayed on screen throughout, so it still
    // wants the window, and takes it back once the restored page leaves.
    await attachBrowserView("sidebar");
    await detachBrowserView("sidebar");
    expect(calls().slice(4)).toEqual(["sidebar", "other"]);
    await detachBrowserView("other");
    expect(calls().at(-1)).toBeNull();
  });

  it("asks nothing of a shell without the embedded browser", async () => {
    Reflect.deleteProperty(window, "omnigentDesktop");
    await attachBrowserView("a");
    await detachBrowserView("a");
    expect(browserSetActive).not.toHaveBeenCalled();
  });
});
