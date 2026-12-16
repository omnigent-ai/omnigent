// ⌘K › Link a pull request… through each palette, with the real picker: cancelling the picker
// returns the keyboard to where the user opened ⌘K from.
import type * as UseConversationsModule from "@/hooks/useConversations";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ComponentType, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as UseSessionPullRequestsModule from "@/newPullRequestPage/hooks/useSessionPullRequests";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { usePullRequestAttachStore } from "@/store/pullRequestAttach";

vi.mock("@/lib/routing", () => ({
  useNavigate: () => vi.fn(),
  useLocation: () => ({ pathname: "/", search: "", hash: "", state: null, key: "default" }),
}));
// The tabs sidebar's flag, under which features offer ⌘K their commands.
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ session_search_scope: true, features: { workspace_sidebar_v2: true } }),
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useConversations: () => ({ data: { pages: [{ data: [] }] }, isFetching: false }),
  useSessionSearch: () => ({ isFetching: false }),
  useProjects: () => ({ data: [] }),
}));
// A session whose host serves the new page.
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  usePullRequestPageRoute: () => ({ route: "server", key: "server", served: new Set<string>() }),
}));
vi.mock("../linkPullRequestAvailability", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useLinkPullRequestAvailability: () => ({ available: true }),
}));
vi.mock("@/newPullRequestPage/hooks/usePullRequests", () => ({
  usePullRequestInfo: () => ({
    data: {
      object: "session.github.info",
      available: true,
      provider: "github",
      tracking_available: true,
      repo: { name_with_owner: "acme/app" },
      prs: [],
      pr: null,
    },
    error: null,
  }),
  useUpdateSessionPr: () => ({ mutateAsync: vi.fn() }),
  useCachedPullRequestInfo: () => ({ error: null }),
}));
vi.mock("@/newPullRequestPage/hooks/useSessionPullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionPullRequestsModule>()),
  storesSessionPullRequests: () => true,
  useSessionPullRequests: () => ({ data: { prs: [], synced: true }, isError: false }),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceAsleep: () => false,
  useWorkspaceServeable: () => true,
}));
vi.mock("@/hooks/useSandboxResume", () => ({
  useSandboxResume: () => ({
    status: "none",
    failure: null,
    availability: { available: true },
    resume: () => {},
  }),
}));

import { CommandPalette, type CommandPaletteProps } from "../CommandPalette";
import { QuickPickCommandPalette } from "../QuickPickCommandPalette";
import { PullRequestLinkOverlays } from "./PullRequestLinkOverlays";

beforeEach(() => {
  usePaletteCommandsStore.setState({ groups: {} });
  usePullRequestAttachStore.setState({ openSessionId: null, drafts: {}, attempts: {} });
});
afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe.each([
  ["the classic palette", CommandPalette],
  ["the QuickPick palette", QuickPickCommandPalette],
] as [string, ComponentType<CommandPaletteProps>][])(
  "⌘K › Link a pull request… in %s",
  (_name, Palette) => {
    /** ⌘K opened from a terminal's input, with no trigger button, as the app opens it. */
    function App() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <textarea
            aria-label="Terminal input"
            onKeyDown={(event) => {
              if (event.metaKey && event.key === "k") setOpen(true);
            }}
          />
          <Palette
            open={open}
            onOpenChange={setOpen}
            onToggleLeftSidebar={vi.fn()}
            onToggleRightSidebar={vi.fn()}
          />
          <PullRequestLinkOverlays sessionId="conv_1" />
        </>
      );
    }

    it("opens the picker, and cancelling it gives the keyboard back to where ⌘K opened", async () => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <App />
        </QueryClientProvider>,
      );
      const terminal = screen.getByRole("textbox", { name: "Terminal input" });
      terminal.focus();
      fireEvent.keyDown(terminal, { key: "k", metaKey: true });
      const input = await screen.findByTestId("command-palette-input");
      await vi.waitFor(() => expect(input).toHaveFocus());
      fireEvent.change(input, { target: { value: "link a pull" } });
      fireEvent.click(await screen.findByRole("option", { name: /Link a pull request…/ }));

      const picker = await screen.findByRole("combobox", { name: "Link a pull request" });
      await vi.waitFor(() => expect(picker).toHaveFocus());
      expect(screen.queryByTestId("command-palette-input")).toBeNull();
      act(() => {
        fireEvent.keyDown(picker, { key: "Escape" });
      });
      await vi.waitFor(() =>
        expect(screen.queryByRole("combobox", { name: "Link a pull request" })).toBeNull(),
      );
      await vi.waitFor(() => expect(terminal).toHaveFocus());
    });
  },
);
