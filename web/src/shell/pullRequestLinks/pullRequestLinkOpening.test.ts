// Where a PR link opens on a plain click, and what that click does, outside any one view.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { openPullRequestOnPlainClick, pullRequestLinkOpening } from "./pullRequestLinkOpening";

const PR_URL = "https://github.com/acme/app/pull/12";

describe("pullRequestLinkOpening", () => {
  const pullRequest = {
    provider: "github" as const,
    host: "github.com",
    repository: "acme/app",
    number: 12,
    url: PR_URL,
  };
  const opening = (workspaceTab: boolean, intent: "automatic" | "omnigent" | "github") =>
    pullRequestLinkOpening(pullRequest, { workspaceTab, intent, automatic: "omnigent" });

  it("opens where chosen, and the card offers the other place where it can open", () => {
    expect(opening(true, "automatic")).toMatchObject({
      destination: "omnigent",
      click: { id: "open-in-workspace" },
      card: { id: "open-on-provider" },
    });
    expect(opening(true, "github")).toMatchObject({
      destination: "github",
      click: { id: "open-on-provider" },
      card: { id: "open-in-workspace" },
    });
  });

  it("opens on its host without PR tabs, and the card then offers nothing", () => {
    expect(opening(false, "omnigent")).toMatchObject({
      destination: "github",
      click: { id: "open-on-provider" },
      card: null,
    });
  });

  it("keeps the page the link names when it opens on its host", () => {
    const files = `${PR_URL}/files`;
    const result = pullRequestLinkOpening(pullRequest, {
      workspaceTab: true,
      intent: "github",
      automatic: "omnigent",
      linkHref: files,
    });
    expect(result?.click.href).toBe(files);
  });
});

describe("openPullRequestOnPlainClick", () => {
  /** A plain left click, which records whether its default was prevented. */
  const plainClick = () => {
    const event = {
      defaultPrevented: false,
      button: 0,
      shiftKey: false,
      altKey: false,
      metaKey: false,
      ctrlKey: false,
      preventDefault: vi.fn(() => {
        event.defaultPrevented = true;
      }),
    };
    return event;
  };
  let click: ReturnType<typeof plainClick>;
  const pageCommand = (href: string) =>
    ({ id: "open-on-provider", href, availability: { available: true } }) as never;

  beforeEach(() => {
    click = plainClick();
  });
  afterEach(() => vi.restoreAllMocks());

  it("leaves the link's own click alone when the destination is the link's page", () => {
    const openInWorkspace = vi.fn();
    openPullRequestOnPlainClick(click, pageCommand(`${PR_URL}/files`), {
      linkHref: `${PR_URL}/files`,
      conversationId: "conv_1",
      openInWorkspace,
    });
    expect(click.preventDefault).not.toHaveBeenCalled();
    expect(openInWorkspace).not.toHaveBeenCalled();
  });

  it("follows a destination with a page of its own instead of the link", () => {
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    openPullRequestOnPlainClick(click, pageCommand("https://review.example.com/acme/app/12"), {
      linkHref: PR_URL,
      conversationId: "conv_1",
      openInWorkspace: vi.fn(),
    });
    expect(click.preventDefault).toHaveBeenCalled();
    expect(opened).toHaveBeenCalled();
  });
});
