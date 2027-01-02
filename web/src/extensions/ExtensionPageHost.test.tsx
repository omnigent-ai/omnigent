import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ExtensionCatalogItem, ExtensionPage } from "./types";

vi.mock("./ExtensionProvider", () => ({
  useRefreshExtensions: () => async () => [],
}));
vi.mock("./services/useExtensionHostServices", () => ({
  useExtensionHostServices: () => ({ methods: {}, events: {} }),
}));
vi.mock("./ExtensionViewHost", () => ({
  ExtensionViewHost: () => <div>sandboxed bundle view</div>,
}));

import { ExtensionPageHost } from "./ExtensionPageHost";

const extension = { id: "acme.review" } as ExtensionCatalogItem;
const bundlePage: ExtensionPage = {
  id: "acme.review.dashboard",
  title: "Review dashboard",
  route: "dashboard",
  view: "dashboard",
};

describe("ExtensionPageHost", () => {
  it("frames a page's same-origin path, unsandboxed, in place of the bundle", () => {
    const page = { ...bundlePage, frame_path: "/reports/" };
    render(<ExtensionPageHost resolved={{ extension, page }} />);

    const frame = screen.getByTitle("Review dashboard");
    expect(frame.tagName).toBe("IFRAME");
    expect(frame.getAttribute("src")).toBe("/reports/");
    expect(frame.hasAttribute("sandbox")).toBe(false);
    expect(frame.hasAttribute("srcdoc")).toBe(false);
    expect(screen.queryByText("sandboxed bundle view")).toBeNull();
    expect(screen.getByRole("status", { name: "Loading extension" })).toBeInTheDocument();

    fireEvent.load(frame);

    expect(screen.queryByRole("status", { name: "Loading extension" })).toBeNull();
  });

  it("keeps the sandboxed bundle view for a page without a frame path", () => {
    render(<ExtensionPageHost resolved={{ extension, page: bundlePage }} />);

    expect(screen.getByText("sandboxed bundle view")).toBeInTheDocument();
    expect(document.querySelector("iframe")).toBeNull();
  });

  it("keeps the sandboxed bundle view when an older server sends no frame path", () => {
    const page = { ...bundlePage, frame_path: null };
    render(<ExtensionPageHost resolved={{ extension, page }} />);

    expect(screen.getByText("sandboxed bundle view")).toBeInTheDocument();
  });
});
