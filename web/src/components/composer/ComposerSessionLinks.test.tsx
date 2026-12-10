// The Session links menu lists what the agent produced in this session and pins any of it, or a
// pasted address, as a chip above the composer that opens it.

import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AnyBlock, BlockContext } from "@/lib/blocks";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import type { ComposerPullRequest } from "@/hooks/useComposerGitStatus";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { useChatStore } from "@/store/chatStore";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server.example.com",
}));

import { resetPinnedSessionLinksForTests } from "@/lib/pinnedSessionLinks";
import { ComposerPinnedLinks, ComposerSessionLinksMenu } from "./ComposerSessionLinks";

const ctx = {} as BlockContext;
const openFile = vi.fn();
const FILE_VIEWER = {
  openFile,
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "conv-1",
  workspaceRoot: "/ws",
  workspaceHome: null,
};

const BLOCKS: AnyBlock[] = [
  {
    type: "text_done",
    ctx,
    fullText: "The [dashboard](http://localhost:3004/) is running.",
    hasCodeBlocks: false,
  },
  {
    type: "tool_group",
    ctx,
    iteration: 0,
    executions: [
      {
        name: "Write",
        arguments: { file_path: "/ws/docs/plan.md", content: "# Plan" },
        argsSummary: "",
        callId: "call_1",
        agentName: "agent",
        executedBy: "server",
        output: null,
      },
    ],
  },
];

const PR = {
  repository: "example-org/app",
  number: 12,
  url: "https://github.com/example-org/app/pull/12",
  title: "Add the dashboard",
  provider: "github",
} as ComposerPullRequest;

function renderBar(conversationId = "conv-1", prs: ComposerPullRequest[] = []) {
  return render(
    <FileViewerContext.Provider value={FILE_VIEWER}>
      <ComposerPinnedLinks conversationId={conversationId} />
      <ComposerSessionLinksMenu conversationId={conversationId} pullRequests={prs} />
    </FileViewerContext.Provider>,
  );
}

const menuButton = () => screen.getByRole("button", { name: "Session links" });
const menu = () => screen.getByRole("dialog", { name: "Session links" });
const chips = () => screen.queryByRole("list", { name: "Pinned links" });

beforeEach(() => {
  useChatStore.setState({ blocks: BLOCKS, hasMoreHistory: false, conversationId: "conv-1" });
});

afterEach(() => {
  cleanup();
  resetPinnedSessionLinksForTests();
  window.localStorage.clear();
  openFile.mockReset();
  useChatStore.setState({ blocks: [], hasMoreHistory: false });
});

describe("ComposerSessionLinksMenu", () => {
  it("lists the session's links, files and pull requests", async () => {
    const user = userEvent.setup();
    renderBar("conv-1", [PR]);
    await user.click(menuButton());
    const links = within(menu()).getByRole("region", { name: "Links" });
    expect(within(links).getByRole("link", { name: /dashboard/ })).toHaveAttribute(
      "href",
      "http://localhost:3004/",
    );
    const files = within(menu()).getByRole("region", { name: "Files" });
    expect(within(files).getByText("plan.md")).toBeInTheDocument();
    const prs = within(menu()).getByRole("region", { name: "Pull requests" });
    expect(within(prs).getByRole("link", { name: /Add the dashboard/ })).toHaveAttribute(
      "href",
      PR.url,
    );
  });

  it("pins a listed link as a chip that opens it, and unpins it", async () => {
    const user = userEvent.setup();
    renderBar();
    expect(chips()).toBeNull();
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin dashboard" }));

    const chip = within(chips()!).getByRole("link", { name: "dashboard" });
    expect(chip).toHaveAttribute("href", "http://localhost:3004/");
    expect(chip).toHaveAttribute("target", "_blank");
    expect(menuButton()).toHaveTextContent("1");
    const pinned = within(menu()).getByRole("region", { name: "Pinned" });
    await user.click(within(pinned).getByRole("button", { name: "Unpin dashboard" }));
    expect(chips()).toBeNull();
  });

  it("pins a file that opens in the file viewer", async () => {
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin plan.md" }));
    await user.click(within(chips()!).getByRole("button", { name: "plan.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/plan.md");
  });

  it("pins a pasted address and explains one it can't read", async () => {
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    const input = within(menu()).getByRole("textbox", { name: "Link to pin" });
    await user.type(input, "not a link{Enter}");
    expect(within(menu()).getByRole("status")).toHaveTextContent("Enter a web address");
    expect(chips()).toBeNull();

    await user.clear(input);
    await user.type(input, "example.com/status{Enter}");
    expect(within(chips()!).getByRole("link", { name: "example.com/status" })).toHaveAttribute(
      "href",
      "https://example.com/status",
    );
    expect(input).toHaveValue("");
  });

  it("keeps each session's pins apart and keeps them after the transcript changes", async () => {
    const user = userEvent.setup();
    const { unmount } = renderBar("conv-1");
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin dashboard" }));
    unmount();

    renderBar("conv-2").unmount();
    expect(chips()).toBeNull();

    act(() => useChatStore.setState({ blocks: [] }));
    renderBar("conv-1");
    expect(within(chips()!).getByRole("link", { name: "dashboard" })).toBeInTheDocument();
  });

  it("says when older messages aren't loaded and when there is nothing yet", async () => {
    useChatStore.setState({ blocks: [], hasMoreHistory: true });
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    expect(menu()).toHaveTextContent("Links and files the agent shares");
    expect(menu()).toHaveTextContent("Only loaded messages are listed");
  });
});
