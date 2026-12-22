import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import type { ServerInfo } from "./capabilities";
import { CapabilitiesContext } from "./CapabilitiesContext";
import { joinTitle, useAppNameTitle, useDocumentTitle } from "./documentTitle";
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

describe("useAppNameTitle", () => {
  function Root({ children }: { children: ReactNode }) {
    useAppNameTitle("Acme Agent");
    return withInfo(children, branded);
  }

  it("titles a page that sets no title with the branded name, and lets a page's title win", () => {
    document.title = "Omnigent";
    const view = render(
      <Root>
        <Page title="Inbox" />
      </Root>,
    );
    expect(document.title).toBe("Inbox");
    view.unmount();
    // A first load straight onto a page without its own title.
    document.title = "Omnigent";
    render(<Root>{null}</Root>);
    expect(document.title).toBe("Acme Agent");
  });
});

describe("joinTitle", () => {
  it("joins the non-empty parts with a middle dot", () => {
    expect(joinTitle("Reviewer", "Payments")).toBe("Reviewer · Payments");
    expect(joinTitle("Settings", null, " ", "General")).toBe("Settings · General");
  });
});
