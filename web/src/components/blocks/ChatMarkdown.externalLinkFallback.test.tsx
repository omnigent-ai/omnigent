// A chat link rendered with target="_blank" is unusable where the embedding
// host withholds popup creation (e.g. a workspace browser pane): the click is
// silently swallowed — no new tab, no navigation. The link renderer must keep
// the new-tab behavior where popups work and fall back to a same-tab
// navigation where they don't, while leaving modified clicks (and native
// shells, whose window-open policy routes links itself) to the platform.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setOmnigentHostConfig } from "@/lib/host";
import type * as NativeBridge from "@/lib/nativeBridge";
import { RoutingProvider, basenamedRouting } from "@/lib/routing";
import { MemoryRouter, useLocation } from "react-router-dom";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

const nativeShell = vi.hoisted(() => ({ native: false }));

vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridge>()),
  isNativeShell: () => nativeShell.native,
}));

const LINK_URL = "https://example.com/page";

let followedLinks: HTMLAnchorElement[];

beforeEach(() => {
  followedLinks = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    followedLinks.push(this);
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  nativeShell.native = false;
  setOmnigentHostConfig({});
});

const FILE_VIEWER = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: undefined,
  workspaceRoot: "/home/u/ws",
  workspaceHome: "/home/u",
};

function renderExternalLink(href = LINK_URL, routedFrom?: string, basename?: string): HTMLElement {
  renderMarkdown(`[docs](${href})`, routedFrom, basename);
  return screen.getByText(/^docs(?: \[blocked\])?$/);
}

function renderMarkdown(text: string, routedFrom?: string, basename?: string): void {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const markdown = (
    <QueryClientProvider client={client}>
      <FileViewerContext.Provider value={FILE_VIEWER}>
        <FilePathAwareMessageResponse>{text}</FilePathAwareMessageResponse>
      </FileViewerContext.Provider>
    </QueryClientProvider>
  );
  const routed =
    routedFrom === undefined ? (
      markdown
    ) : (
      <MemoryRouter initialEntries={[routedFrom]}>
        {markdown}
        <LocationProbe />
      </MemoryRouter>
    );
  render(
    basename === undefined ? (
      routed
    ) : (
      <RoutingProvider value={basenamedRouting(basename)}>{routed}</RoutingProvider>
    ),
  );
}

function LocationProbe() {
  const location = useLocation();
  return (
    <span data-testid="location" data-state={JSON.stringify(location.state)}>
      {location.pathname}
    </span>
  );
}

function click(link: HTMLElement, init: MouseEventInit = {}): MouseEvent {
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
  link.dispatchEvent(event);
  return event;
}

describe("external chat link clicks", () => {
  it("keeps the new-tab attributes Streamdown renders", () => {
    const link = renderExternalLink();
    expect(link).toHaveAttribute("href", LINK_URL);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("opens a new tab on a plain click where popups are granted", () => {
    const popupDocument = document.implementation.createHTMLDocument();
    const popup = { opener: window, document: popupDocument } as Window;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(popup);

    const event = click(renderExternalLink());

    expect(event.defaultPrevented).toBe(true);
    expect(openSpy).toHaveBeenCalledWith("about:blank", "_blank");
    expect(popup.opener).toBeNull();
    expect(followedLinks).toHaveLength(1);
    expect(followedLinks[0].ownerDocument).toBe(popupDocument);
    expect(followedLinks[0].href).toBe(LINK_URL);
    expect(followedLinks[0].target).toBe("_self");
    expect(followedLinks[0].rel).toBe("noopener noreferrer");
  });

  it("falls back to a same-tab navigation where popup creation is withheld", () => {
    vi.spyOn(window, "open").mockReturnValue(null);

    const event = click(renderExternalLink());

    expect(event.defaultPrevented).toBe(true);
    expect(followedLinks).toHaveLength(1);
    expect(followedLinks[0].ownerDocument).toBe(document);
    expect(followedLinks[0].href).toBe(LINK_URL);
    expect(followedLinks[0].target).toBe("_self");
    expect(followedLinks[0].rel).toBe("noopener noreferrer");
  });

  it.each([
    ["ctrl-click", { ctrlKey: true }],
    ["meta-click", { metaKey: true }],
    ["shift-click", { shiftKey: true }],
    ["alt-click", { altKey: true }],
    ["middle-click", { button: 1 }],
  ])("leaves %s to the browser", (_label, init) => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    const event = click(renderExternalLink(), init);

    expect(event.defaultPrevented).toBe(false);
    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });

  it("leaves native shells on their own window-open policy", () => {
    // A native shell routes _blank externally and reports null from
    // window.open regardless, so the fallback would navigate twice.
    nativeShell.native = true;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    const event = click(renderExternalLink());

    expect(event.defaultPrevented).toBe(false);
    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });

  it("does not follow an already-cancelled click", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const link = renderExternalLink();
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    event.preventDefault();
    link.dispatchEvent(event);

    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });

  it.each([
    ["a browser, which hands it to the OS", false],
    ["the desktop shell, which asks before opening it", true],
  ])("leaves a session link to another server to %s", (_label, native) => {
    nativeShell.native = native;
    const sessionLink = "omnigent://127.0.0.1:53694/c/e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9";
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    const link = renderExternalLink(sessionLink);
    expect(link).toHaveAttribute("href", sessionLink);
    expect(link).toHaveAttribute("target", "_blank");
    const event = click(link);

    expect(event.defaultPrevented).toBe(false);
    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });

  it.each([
    ["a browser", false],
    ["the desktop shell", true],
  ])("opens a session link to this server in the app in %s", async (_label, native) => {
    nativeShell.native = native;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const link = renderExternalLink(
      `omnigent://${window.location.host}/c/worker_1`,
      "/c/coordinator",
    );
    expect(link).toHaveAttribute("href", "/c/worker_1");
    expect(link).not.toHaveAttribute("target");
    const event = click(link);

    expect(event.defaultPrevented).toBe(true);
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/c/worker_1"));
    expect(openSpy).not.toHaveBeenCalled();
  });

  it.each([
    ["a browser", false],
    ["the desktop shell", true],
  ])("opens a space link to this server in the app in %s", async (_label, native) => {
    nativeShell.native = native;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const link = renderExternalLink(`${window.location.origin}/space/space_1`, "/c/coordinator");
    const event = click(link);

    expect(event.defaultPrevented).toBe(true);
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/space/space_1"));
    expect(screen.getByTestId("location")).toHaveAttribute("data-state", '{"inApp":true}');
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("opens an embedded workspace's copied space link in the desktop shell's app", async () => {
    nativeShell.native = true;
    setOmnigentHostConfig({
      transformShareLink: (path) => `${window.location.origin}${path}?o=1001`,
    });
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const href = `${window.location.origin}/omnigent/space/space_1?o=1001`;
    const link = renderExternalLink(href, "/omnigent/c/coordinator", "/omnigent");
    expect(link).toHaveAttribute("href", href);
    const event = click(link);

    expect(event.defaultPrevented).toBe(true);
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/omnigent/space/space_1"),
    );
    expect(screen.getByTestId("location")).toHaveAttribute("data-state", '{"inApp":true}');
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("leaves a modifier click on a space link to this server to the link", () => {
    setOmnigentHostConfig({
      transformShareLink: (path) => `${window.location.origin}${path}?o=1001`,
    });
    const href = `${window.location.origin}/omnigent/space/space_1?o=1001`;
    const link = renderExternalLink(href, "/omnigent/c/coordinator", "/omnigent");
    const event = click(link, { ctrlKey: true });

    expect(event.defaultPrevented).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent("/omnigent/c/coordinator");
  });

  it("leaves a space link to another workspace on this host to the desktop shell", () => {
    nativeShell.native = true;
    setOmnigentHostConfig({
      transformShareLink: (path) => `${window.location.origin}${path}?o=1001`,
    });
    const href = `${window.location.origin}/omnigent/space/space_1?o=2002`;
    const link = renderExternalLink(href, "/omnigent/c/coordinator", "/omnigent");
    expect(link).toHaveAttribute("target", "_blank");
    const event = click(link);

    expect(event.defaultPrevented).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent("/omnigent/c/coordinator");
  });

  it("links a session link to this server under the base path outside the router", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    try {
      const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
      const link = renderExternalLink(`omnigent://${window.location.host}/c/worker_1`);
      expect(link).toHaveAttribute("href", "/proxy/6767/c/worker_1");
      expect(link).not.toHaveAttribute("target");
      const event = click(link);

      expect(event.defaultPrevented).toBe(false);
      expect(openSpy).not.toHaveBeenCalled();
    } finally {
      delete window.__OMNIGENT_BASE_PATH__;
    }
  });

  it("keeps an embedded workspace's copied space link outside the router", () => {
    setOmnigentHostConfig({
      transformShareLink: (path) => `${window.location.origin}${path}?o=1001`,
    });
    const href = `${window.location.origin}/omnigent/space/space_1?o=1001`;
    const link = renderExternalLink(href, undefined, "/omnigent");

    expect(link).toHaveAttribute("href", href);
    expect(link).toHaveAttribute("target", "_blank");
  });

  it("leaves mail links to the browser without opening an empty tab", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    const event = click(renderExternalLink("mailto:docs@example.com"));

    expect(event.defaultPrevented).toBe(false);
    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });

  it.each([
    "javascript:invalid",
    "javascript:12",
    "javascript:example.md:12",
    "javascript:12-18",
    "javascript:example.md:12-18",
    "data:text/plain,invalid",
    "vbscript:invalid",
  ])("never follows a sanitized %s URL", (href) => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    click(renderExternalLink(href));

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(openSpy).not.toHaveBeenCalled();
    expect(followedLinks).toEqual([]);
  });
});

describe("web addresses in inline code", () => {
  const REPORT_URL = "http://localhost:3000/report#knowledge";

  function renderAddressLink(text = `Open \`${REPORT_URL}\`:`): HTMLElement {
    renderMarkdown(text);
    return screen.getByRole("link");
  }

  it("links the code span to its own text in a new tab", () => {
    const link = renderAddressLink();

    expect(link).toHaveAttribute("href", REPORT_URL);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    // The visible text stays the code span as written, without the trailing colon.
    expect(within(link).getByText(REPORT_URL).tagName).toBe("CODE");
    expect(link).toHaveTextContent(/^http:\/\/localhost:3000\/report#knowledge$/);
    expect(link).not.toHaveAttribute("title");
  });

  it("adds http:// to a bare local address", () => {
    const link = renderAddressLink("Open `localhost:3000/report`");

    expect(link).toHaveAttribute("href", "http://localhost:3000/report");
    expect(link).toHaveTextContent(/^localhost:3000\/report$/);
  });

  it("opens a plain click through the popup fallback", () => {
    const popupDocument = document.implementation.createHTMLDocument();
    const popup = { opener: window, document: popupDocument } as Window;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(popup);

    const event = click(within(renderAddressLink()).getByText(REPORT_URL));

    expect(event.defaultPrevented).toBe(true);
    expect(openSpy).toHaveBeenCalledWith("about:blank", "_blank");
    expect(popup.opener).toBeNull();
    expect(followedLinks).toHaveLength(1);
    expect(followedLinks[0].ownerDocument).toBe(popupDocument);
    expect(followedLinks[0].href).toBe(REPORT_URL);
  });

  it("opens on Enter once the link has focus", async () => {
    const user = userEvent.setup();
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const link = renderAddressLink();

    await user.tab();
    expect(link).toHaveFocus();
    await user.keyboard("{Enter}");

    expect(openSpy).toHaveBeenCalledWith("about:blank", "_blank");
    expect(followedLinks).toHaveLength(1);
    expect(followedLinks[0].href).toBe(REPORT_URL);
  });

  it.each([
    ["a command", "Run `curl http://localhost:3000`"],
    ["a script URL", "Avoid `javascript:alert(1)`"],
    ["an address with credentials", "See `https://good.example@bad.example/`"],
    ["a bare host", "Edit `example.com`"],
  ])("keeps %s as code", (_label, text) => {
    renderMarkdown(text);

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});
