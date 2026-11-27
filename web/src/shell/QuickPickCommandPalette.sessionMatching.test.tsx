// The QuickPick palette matches loaded sessions as the user types, and finds the session
// linked to a pasted `#123` or pull request link.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ContextType } from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SidebarDataContext } from "@/hooks/useSidebarData";
import type * as SidebarDataModule from "@/hooks/useSidebarData";

import { QuickPickCommandPalette } from "./QuickPickCommandPalette";
import { PULL_REQUEST_NOT_FOUND } from "./usePaletteSessionSearch";

const navigate = vi.fn();
vi.mock("@/lib/routing", () => ({
  useNavigate: () => navigate,
  useLocation: () => ({ pathname: "/", search: "", hash: "", state: null, key: "default" }),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ session_search_scope: true, session_pull_requests: true }),
}));
// The palette reads the sidebar's rows through its selector hooks; feed them the same rows.
const sidebarPages = vi.hoisted(() => ({
  current: undefined as { pages: { data: unknown[] }[] } | undefined,
}));
vi.mock("@/hooks/useSidebarData", async (importOriginal) => ({
  ...(await importOriginal<typeof SidebarDataModule>()),
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(() => sidebarPages.current),
}));
const useConversations = vi.fn();
const useSessionSearch = vi.fn((..._args: unknown[]): unknown => ({ isFetching: false }));
vi.mock("@/hooks/useConversations", () => ({
  useConversations: (...args: unknown[]) => useConversations(...args),
  useSessionSearch: (...args: unknown[]) => useSessionSearch(...args),
  useProjects: () => ({ data: [] }),
  isAbortTimeout: () => false,
}));

beforeEach(() => {
  navigate.mockClear();
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  useSessionSearch.mockImplementation(() => ({ isFetching: false }));
});

/** Only the sidebar's loaded and pinned rows, the parts the palette reads. */
function sidebarDataWith(loadedRows: Record<string, unknown>[]) {
  return { loadedRows, pinned: { data: { conversations: [] } } } as unknown as ContextType<
    typeof SidebarDataContext
  >;
}

function renderPalette(sidebarRows?: Record<string, unknown>[]) {
  const sidebarData = sidebarRows ? sidebarDataWith(sidebarRows) : null;
  sidebarPages.current = sidebarRows ? { pages: [{ data: sidebarRows }] } : undefined;
  const palette = (
    <QuickPickCommandPalette
      open
      onOpenChange={vi.fn()}
      onToggleLeftSidebar={vi.fn()}
      onToggleRightSidebar={vi.fn()}
    />
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      {sidebarData ? (
        <SidebarDataContext.Provider value={sidebarData}>{palette}</SidebarDataContext.Provider>
      ) : (
        palette
      )}
    </QueryClientProvider>,
  );
  return { input: screen.getByTestId("command-palette-input") };
}

describe("QuickPickCommandPalette session matching", () => {
  const sessionNames = () =>
    within(screen.getByRole("group", { name: "Sessions" }))
      .getAllByRole("option")
      .map((option) => option.textContent ?? "");
  const listLoaded = (rows: Record<string, unknown>[]) =>
    useConversations.mockReturnValue({ data: { pages: [{ data: rows }] }, isFetching: false });
  const linked = (number: number) => ({
    url: `https://github.com/acme/app/pull/${number}`,
    provider: "github",
    repository: "acme/app",
    number,
  });

  it("lists a loaded session as soon as the query matches it, marking each matched letter", () => {
    listLoaded([
      { id: "c1", title: "Fix the parser", agent_name: null, updated_at: 1 },
      { id: "c2", title: "Deploy API", agent_name: null, updated_at: 2 },
    ]);
    const { input } = renderPalette();
    fireEvent.change(input, { target: { value: "fxprs" } });
    // Before the debounce lets the server search: the loaded session already shows.
    expect(sessionNames()).toEqual([expect.stringContaining("Fix the parser")]);
    const marks = screen.getByRole("option", { name: /Fix the parser/ }).querySelectorAll("mark");
    expect([...marks].map((mark) => mark.textContent).join("")).toBe("Fxprs");
  });

  it("ranks the server's title matches with the loaded ones, listing each session once", async () => {
    // A full group of loaded sessions that match only by their branches' scattered characters.
    const branchMatches = Array.from({ length: 8 }, (_, index) => ({
      id: `b${index}`,
      title: `Review PROJ-7310${index}`,
      agent_name: null,
      git_branch: `proj-7310${index}-retry-2026-06-04-0`,
    }));
    listLoaded([...branchMatches, { id: "c1", title: "PROJ-72640 notes", agent_name: null }]);
    useSessionSearch.mockImplementation((_query: unknown, scope: unknown) =>
      scope === "content"
        ? { isFetching: false }
        : {
            isFetching: false,
            data: {
              pages: [
                {
                  data: [
                    { id: "k9", title: "Implement PROJ-72640 export", agent_name: null },
                    { id: "c1", title: "PROJ-72640 notes", agent_name: null },
                  ],
                },
              ],
            },
          },
    );
    const { input } = renderPalette();
    fireEvent.change(input, { target: { value: "PROJ-72640" } });
    await waitFor(() => expect(sessionNames()).toHaveLength(9));
    expect(sessionNames()[0]).toContain("PROJ-72640 notes");
    expect(sessionNames()[1]).toContain("Implement PROJ-72640 export");
    const marks = screen.getByRole("option", { name: /Implement/ }).querySelectorAll("mark");
    expect([...marks].map((mark) => mark.textContent)).toEqual(["PROJ-72640"]);
  });

  it("shows where a session's messages matched under a loose name match, the query marked", async () => {
    listLoaded([{ id: "c1", title: "Refactor the payment retry worker", agent_name: null }]);
    useSessionSearch.mockImplementation((query: unknown, scope: unknown) =>
      scope === "content" && query === "rotate"
        ? {
            isFetching: false,
            data: {
              pages: [
                {
                  data: [
                    {
                      id: "c1",
                      title: "Refactor the payment retry worker",
                      agent_name: null,
                      search_snippet: "We should rotate the staging keys soon.",
                    },
                  ],
                },
              ],
            },
          }
        : { isFetching: false },
    );
    const { input } = renderPalette();
    fireEvent.change(input, { target: { value: "rotate" } });
    const row = await screen.findByRole("option", { name: /rotate the staging keys/ });
    // One row, under the name it matched by, with the excerpt as its second line.
    expect(sessionNames()).toHaveLength(1);
    expect(row).toHaveTextContent("Refactor the payment retry worker");
    expect(screen.queryByRole("group", { name: "In messages" })).toBeNull();
    const marked = [...row.querySelectorAll("mark")].map((mark) => mark.textContent);
    expect(marked).toContain("rotate");
  });

  it("keeps a loaded session archived since it loaded, marked archived", () => {
    listLoaded([{ id: "c1", title: "Kestrel notes", agent_name: null, archived: true }]);
    const { input } = renderPalette();
    fireEvent.change(input, { target: { value: "kestrel" } });
    expect(sessionNames()).toEqual([expect.stringContaining("Archived")]);
  });

  it.each(["#42", "PR 42", "42", "https://github.com/acme/app/pull/42/files"])(
    "finds the session linked to %s and opens it",
    (reference) => {
      listLoaded([
        { id: "c1", title: "Parser fix", agent_name: null, pull_request: linked(42) },
        { id: "c2", title: "Other", agent_name: null, pull_request: linked(7) },
      ]);
      const { input } = renderPalette();
      fireEvent.change(input, { target: { value: reference } });
      expect(sessionNames()).toEqual([expect.stringContaining("Parser fix")]);
      fireEvent.keyDown(input, { key: "Enter" });
      expect(navigate).toHaveBeenCalledWith("/c/c1");
    },
  );

  it("says when no loaded session links the pull request", () => {
    listLoaded([{ id: "c1", title: "Parser fix", agent_name: null, pull_request: linked(42) }]);
    const { input } = renderPalette();
    fireEvent.change(input, { target: { value: "#43" } });
    expect(screen.queryByRole("group", { name: "Sessions" })).toBeNull();
    expect(screen.getByText(PULL_REQUEST_NOT_FOUND)).toBeTruthy();
  });

  it("finds a session the sidebar loaded outside the list's window, such as a pinned one", () => {
    listLoaded([{ id: "c1", title: "Recent work", agent_name: null }]);
    const pinned = {
      id: "p1",
      title: "Old pinned fix",
      agent_name: null,
      pull_request: linked(99),
    };
    const { input } = renderPalette([pinned, { id: "c1", title: "Recent work", agent_name: null }]);
    fireEvent.change(input, { target: { value: "#99" } });
    expect(sessionNames()).toEqual([expect.stringContaining("Old pinned fix")]);
    fireEvent.change(input, { target: { value: "recent" } });
    // Listed by both, shown once.
    expect(sessionNames()).toEqual([expect.stringContaining("Recent work")]);
  });
});
