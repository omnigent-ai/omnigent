import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";

const catalog = vi.hoisted(() => ({ loading: true, extensions: [] as unknown[] }));

vi.mock("./ExtensionProvider", () => ({
  useExtensions: () => catalog.extensions,
  useExtensionsLoading: () => catalog.loading,
}));
vi.mock("@/pages/NotFoundPage", () => ({
  NotFoundPage: () => <div>page not found</div>,
}));
vi.mock("./ExtensionPageHost", () => ({
  ExtensionPageHost: () => <div>extension page</div>,
}));

import { ExtensionPageRoute } from "./ExtensionPageRoute";

const sampleExtensions = [
  {
    id: "acme.review",
    pages: [{ id: "acme.review.dashboard", title: "Review dashboard", route: "dashboard" }],
  },
];

function routeTree(info: ServerInfo | "loading") {
  return (
    <CapabilitiesProvider info={info}>
      <MemoryRouter initialEntries={["/extensions/acme.review/dashboard"]}>
        <Routes>
          <Route path="/extensions/:extensionId/*" element={<ExtensionPageRoute />} />
        </Routes>
      </MemoryRouter>
    </CapabilitiesProvider>
  );
}

function renderRoute(info: ServerInfo | "loading" = {} as ServerInfo) {
  return render(routeTree(info));
}

beforeEach(() => {
  catalog.loading = true;
  catalog.extensions = [];
});

describe("ExtensionPageRoute", () => {
  it("shows only a spinner while the extension catalog is unresolved", () => {
    renderRoute();

    expect(screen.getByRole("status", { name: "Loading extension" })).toBeInTheDocument();
    expect(screen.queryByText("page not found")).toBeNull();
  });

  it("shows not found after the extension catalog resolves", () => {
    catalog.loading = false;
    renderRoute();

    expect(screen.getByText("page not found")).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("titles the tab with the extension page's title", () => {
    catalog.loading = false;
    catalog.extensions = sampleExtensions;
    renderRoute();

    expect(screen.getByText("extension page")).toBeInTheDocument();
    expect(document.title).toBe("Review dashboard");
  });

  it("waits for server info before activating a resolved page", () => {
    catalog.loading = false;
    catalog.extensions = sampleExtensions;
    const { rerender } = renderRoute("loading");

    expect(screen.getByRole("status", { name: "Loading extension" })).toBeInTheDocument();
    expect(screen.queryByText("extension page")).toBeNull();

    rerender(routeTree({} as ServerInfo));
    expect(screen.getByText("extension page")).toBeInTheDocument();
  });
});
