import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  attachBrowserView,
  detachBrowserView,
  detachBrowserViews,
  resetBrowserViewAttachmentForTests,
} from "./browserViewAttachment";

const browserSetActive = vi.fn(async () => ({ ok: true }));

beforeEach(() => {
  Object.assign(window, { omnigentDesktop: { browserSetActive } });
});

afterEach(() => {
  resetBrowserViewAttachmentForTests();
  browserSetActive.mockClear();
  Reflect.deleteProperty(window, "omnigentDesktop");
});

describe("browser view attachment", () => {
  it("detaches a page only while it's the last one shown", async () => {
    await attachBrowserView("a");
    await attachBrowserView("b");
    await detachBrowserView("a");
    expect(browserSetActive).not.toHaveBeenCalledWith(null);

    await detachBrowserView("b");
    expect(browserSetActive).toHaveBeenLastCalledWith(null);
    // Nothing shows now, so a second detach asks for nothing.
    await detachBrowserView("b");
    expect(browserSetActive).toHaveBeenCalledTimes(3);
  });

  it("passes focus on with the attach", async () => {
    await attachBrowserView("a", { focus: true });
    expect(browserSetActive).toHaveBeenCalledWith("a", { focus: true });
  });

  it("follows a detach of every page and the restore after it, as the sidebar's navigation does", async () => {
    await attachBrowserView("sidebar");
    await detachBrowserViews();
    // Nothing shows, so a pane leaving the screen meanwhile asks for nothing.
    await detachBrowserView("pane");
    expect(browserSetActive).toHaveBeenCalledTimes(2);

    await attachBrowserView("sidebar");
    await detachBrowserView("pane");
    expect(browserSetActive).toHaveBeenLastCalledWith("sidebar");
    await detachBrowserView("sidebar");
    expect(browserSetActive).toHaveBeenLastCalledWith(null);
  });

  it("asks nothing of a shell without the embedded browser", async () => {
    Reflect.deleteProperty(window, "omnigentDesktop");
    await attachBrowserView("a");
    await detachBrowserView("a");
    expect(browserSetActive).not.toHaveBeenCalled();
  });
});
