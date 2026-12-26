// Guards the browser tab title: a page owns it while shown, the app name fills in
// when nothing does, and an embedding host page keeps its own.
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import type { ServerInfo } from "./capabilities";
import { CapabilitiesContext } from "./CapabilitiesContext";
import { joinTitle, useDocumentTitle, useFallbackDocumentTitle } from "./documentTitle";
import { EmbeddedProvider } from "./embedded";

function Page({ title }: { title: string | null }) {
  useDocumentTitle(title);
  return null;
}

const branded = { branding: { app_name: "Acme Agent" } } as ServerInfo;

function withInfo(children: ReactNode, info: ServerInfo | "loading" = "loading") {
  return <CapabilitiesContext.Provider value={info}>{children}</CapabilitiesContext.Provider>;
}

describe("useDocumentTitle", () => {
  it("includes the server name in page and fallback titles", () => {
    const view = render(withInfo(<Page title="Chat" />, { ...branded, server_name: "Staging" }));
    expect(document.title).toBe("Chat · Staging");
    view.unmount();
    expect(document.title).toBe("Acme Agent · Staging");
  });
  beforeEach(() => {
    document.title = "Host page";
  });

  it("replaces the title on a page change, and falls back to the app name", () => {
    const view = render(withInfo(<Page key="inbox" title="Inbox" />));
    expect(document.title).toBe("Inbox");
    view.rerender(withInfo(<Page key="usage" title="Usage" />));
    expect(document.title).toBe("Usage");
    view.rerender(withInfo(<Page key="untitled" title={null} />));
    expect(document.title).toBe("Omnigent");
    view.rerender(withInfo(<Page key="untitled" title={null} />, branded));
    expect(document.title).toBe("Acme Agent");
    view.rerender(withInfo(<Page key="inbox" title="Inbox" />, branded));
    expect(document.title).toBe("Inbox");
    view.unmount();
    // A page without its own title never keeps the last page's.
    expect(document.title).toBe("Acme Agent");
  });

  it("falls back to the default name when the branded name is blank", () => {
    render(withInfo(<Page title={null} />, { branding: { app_name: " " } } as ServerInfo));
    expect(document.title).toBe("Omnigent");
  });

  it("leaves the host page's title alone when embedded", () => {
    const view = render(
      withInfo(
        <EmbeddedProvider>
          <Page title="Inbox" />
        </EmbeddedProvider>,
        branded,
      ),
    );
    expect(document.title).toBe("Host page");
    view.unmount();
    expect(document.title).toBe("Host page");
  });
});

describe("useFallbackDocumentTitle", () => {
  function Root({ children }: { children?: ReactNode }) {
    useFallbackDocumentTitle();
    return children;
  }

  beforeEach(() => {
    document.title = "Omnigent";
  });

  it("brands a view that sets no title once branding arrives, and lets a page's title win", () => {
    const untitled = render(withInfo(<Root />));
    expect(document.title).toBe("Omnigent");
    untitled.rerender(withInfo(<Root />, branded));
    expect(document.title).toBe("Acme Agent");
    untitled.unmount();

    const titled = render(
      withInfo(
        <Root>
          <Page title="Inbox" />
        </Root>,
      ),
    );
    titled.rerender(
      withInfo(
        <Root>
          <Page title="Inbox" />
        </Root>,
        branded,
      ),
    );
    expect(document.title).toBe("Inbox");
  });

  it("leaves the host page's title alone when embedded", () => {
    document.title = "Host page";
    render(
      withInfo(
        <EmbeddedProvider>
          <Root />
        </EmbeddedProvider>,
        branded,
      ),
    );
    expect(document.title).toBe("Host page");
  });
});

describe("joinTitle", () => {
  it("joins the non-empty parts with a middle dot", () => {
    expect(joinTitle("Reviewer", "Payments")).toBe("Reviewer · Payments");
    expect(joinTitle("Settings", null, " ", "General")).toBe("Settings · General");
  });
});
