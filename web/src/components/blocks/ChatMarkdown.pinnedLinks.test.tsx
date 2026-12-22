import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import { ComposerSessionLinksMenu } from "@/components/composer/ComposerSessionLinks";
import {
  MAX_PINNED_SESSION_LINKS,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
} from "@/lib/pinnedSessionLinks";
import { toast } from "sonner";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server.example.com",
}));

const viewer = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "conv-1",
  workspaceRoot: "/ws",
  workspaceHome: null,
};

afterEach(() => {
  cleanup();
  resetPinnedSessionLinksForTests();
  window.localStorage.clear();
});

describe("chat message link pins", () => {
  it("pins and unpins a message link in the session menu without changing its href", async () => {
    const user = userEvent.setup();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>
            {"[dashboard](http://localhost:3000/)"}
          </FilePathAwareMessageResponse>
          <ComposerSessionLinksMenu conversationId="conv-1" />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const link = screen.getByRole("link", { name: "dashboard" });
    expect(link).toHaveAttribute("href", "http://localhost:3000/");
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(screen.getByRole("button", { name: "Unpin dashboard" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await user.click(screen.getByRole("button", { name: "Session links" }));
    const menu = screen.getByRole("dialog", { name: "Session links" });
    expect(within(menu).getByRole("link", { name: /dashboard/ })).toHaveAttribute(
      "href",
      "http://localhost:3000/",
    );
    await user.keyboard("{Escape}");
    await user.click(screen.getByTestId("chat-link-pin"));
    await user.click(screen.getByRole("button", { name: "Session links" }));
    expect(
      within(screen.getByRole("dialog", { name: "Session links" })).getByText(/Nothing pinned yet/),
    ).toBeVisible();
  });

  it("reports the pin cap from a message without replacing a saved link", async () => {
    const user = userEvent.setup();
    const error = vi.spyOn(toast, "error");
    for (let i = 0; i < MAX_PINNED_SESSION_LINKS; i++) {
      pinSessionLink("conv-1", {
        kind: "url",
        target: `https://example.com/${i}`,
        label: `link ${i}`,
      });
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>
            {"[dashboard](http://localhost:3000/)"}
          </FilePathAwareMessageResponse>
          <ComposerSessionLinksMenu conversationId="conv-1" />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(error).toHaveBeenCalledWith("Unpin a link to pin another (8 at most).");
    expect(screen.getByRole("button", { name: "Pin dashboard" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await user.click(screen.getByRole("button", { name: "Session links" }));
    expect(
      within(screen.getByRole("dialog", { name: "Session links" })).getAllByRole("link"),
    ).toHaveLength(8);
    error.mockRestore();
  });
});
