// The sidebar's saved session list: shown, with the load error, only when the
// viewer's own list fails. Drives the real Sidebar and its data hooks against a
// fetch stub.

import { QueryClient } from "@tanstack/react-query";
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sessionRowsPage } from "@/lib/sidebarData";
import { conversation } from "@/test/sidebarMockHelpers";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { seedSavedSessionList } from "@/test/savedSessionListSeed";

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

let ownListUp = false;

function renderWithoutRetryDelay() {
  return renderSidebar({
    features: {},
    queryClient: new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } }),
  });
}

beforeEach(() => {
  localStorage.clear();
  ownListUp = false;
  seedSavedSessionList("alice", [conversation("conv_saved", { title: "Saved session" })]);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const { pathname, searchParams } = new URL(String(input), "http://localhost");
      if (pathname === "/v1/me") return Response.json({ user_id: "alice" });
      if (pathname === "/v1/sessions/projects") return Response.json([]);
      const ownList =
        pathname === "/v1/sessions" &&
        searchParams.get("visibility") === "mine" &&
        searchParams.get("pinned") !== "true";
      if (ownList && !ownListUp) return new Response("{}", { status: 503 });
      const live = ownList ? [conversation("conv_live", { title: "Live session" })] : [];
      return Response.json(sessionRowsPage(live));
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("Sidebar saved session list", () => {
  it("lists the saved sessions while the list fails, until a retry loads it", async () => {
    renderWithoutRetryDelay();

    expect(await screen.findByText("Saved session")).toBeInTheDocument();
    expect(await screen.findByText(/Some sessions could not be loaded/)).toBeInTheDocument();
    expect(screen.queryByText(/Failed to load/)).toBeNull();

    ownListUp = true;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Live session")).toBeInTheDocument();
    expect(screen.queryByText("Saved session")).toBeNull();
    expect(screen.queryByText(/could not be loaded/)).toBeNull();
  });
});
