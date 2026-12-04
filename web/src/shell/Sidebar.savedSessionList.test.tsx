// The sidebar's saved session list: shown, with the load error, only when the
// viewer's own list fails. Drives the real Sidebar and its data hooks against a
// fetch stub.

import { QueryClient } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { saveSessionList } from "@/lib/savedSessionList";
import { sessionRowsPage, type ScopeCacheData } from "@/lib/sidebarData";
import { conversation } from "@/test/sidebarMockHelpers";
import { renderSidebar } from "@/test/sidebarTestHelpers";

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

const MINE_KEY = ["conversations", "", false, null, "mine"];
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
  const previous = new QueryClient();
  const saved = [conversation("conv_saved", { title: "Saved session" })];
  previous.setQueryData<ScopeCacheData>(MINE_KEY, {
    pages: [sessionRowsPage(saved)],
    pageParams: [undefined],
    windowSize: saved.length,
  });
  saveSessionList(previous, MINE_KEY, "alice")();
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
  it("lists the saved sessions with a partial-load error when the list fails", async () => {
    renderWithoutRetryDelay();

    expect(await screen.findByText("Saved session")).toBeInTheDocument();
    expect(await screen.findByText(/Some sessions could not be loaded/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText(/Failed to load/)).toBeNull();
  });

  it("never lists the saved sessions on a normal load", async () => {
    ownListUp = true;
    renderWithoutRetryDelay();

    expect(screen.queryByText("Saved session")).toBeNull();
    expect(await screen.findByText("Live session")).toBeInTheDocument();
    expect(screen.queryByText("Saved session")).toBeNull();
  });
});
