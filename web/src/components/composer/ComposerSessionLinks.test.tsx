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

import {
  MAX_PINNED_SESSION_LINKS,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
} from "@/lib/pinnedSessionLinks";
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
        output: "File created successfully at: /ws/docs/plan.md",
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
  state: "OPEN",
} as ComposerPullRequest;
const pullRequest = (number: number, state: string, title: string) =>
  ({
    ...PR,
    number,
    url: `https://github.com/example-org/app/pull/${number}`,
    state,
    title,
  }) as ComposerPullRequest;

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
  it("lists the session's links, files and open pull requests", async () => {
    const user = userEvent.setup();
    renderBar("conv-1", [
      PR,
      pullRequest(13, "MERGED", "Ship the old dashboard"),
      pullRequest(14, "CLOSED", "Try another dashboard"),
    ]);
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
    expect(within(prs).getAllByRole("link")).toHaveLength(1);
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
    const links = within(menu()).getByRole("region", { name: "Links" });
    const unpin = within(links).getByRole("button", { name: "Unpin dashboard" });
    expect(unpin).toHaveAttribute("aria-pressed", "true");
    await user.click(unpin);
    expect(chips()).toBeNull();
  });

  it("pins a file whose chip asks the file viewer to open its workspace path", async () => {
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin plan.md" }));
    await user.click(within(chips()!).getByRole("button", { name: "plan.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/plan.md");
  });

  it("disables a file chip where no file viewer can open it", async () => {
    const user = userEvent.setup();
    const { unmount } = renderBar();
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin plan.md" }));
    unmount();
    render(<ComposerPinnedLinks conversationId="conv-1" />);
    expect(within(chips()!).getByRole("button", { name: "plan.md" })).toBeDisabled();
  });

  it("lists and pins a file once when the agent wrote it by absolute and workspace path", async () => {
    const rewrite = {
      type: "tool_group",
      ctx,
      iteration: 1,
      executions: [
        {
          name: "Write",
          arguments: { file_path: "docs/plan.md", content: "# Plan v2" },
          argsSummary: "",
          callId: "call_2",
          agentName: "agent",
          executedBy: "server",
          output: "File created successfully at: docs/plan.md",
        },
      ],
    } satisfies AnyBlock;
    pinSessionLink("conv-1", { kind: "file", target: "/ws/docs/plan.md", label: "plan.md" });
    useChatStore.setState({ blocks: [...BLOCKS, rewrite] });
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    const files = within(menu()).getByRole("region", { name: "Files" });
    expect(within(files).getAllByRole("listitem")).toHaveLength(1);
    await user.click(within(files).getByRole("button", { name: "Unpin plan.md" }));
    expect(chips()).toBeNull();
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
    await user.click(input);
    await user.paste(`https://example.com/${"a".repeat(2048)}`);
    await user.keyboard("{Enter}");
    expect(within(menu()).getByRole("status")).toHaveTextContent("too long to pin");
    expect(chips()).toBeNull();

    await user.clear(input);
    await user.type(input, "localhost:5173/admin{Enter}");
    expect(within(chips()!).getByRole("link", { name: "localhost:5173/admin" })).toHaveAttribute(
      "href",
      "http://localhost:5173/admin",
    );
    expect(input).toHaveValue("");
    expect(within(menu()).queryByRole("status")).toBeNull();
    // The typed address isn't listed, so it leads Links as a pin row.
    const links = within(menu()).getByRole("region", { name: "Links" });
    expect(within(links).getAllByRole("listitem")[0]).toHaveAttribute(
      "data-testid",
      "session-links-pinned-row",
    );

    await user.type(input, "example.com/status{Enter}");
    expect(within(chips()!).getByRole("link", { name: "example.com/status" })).toHaveAttribute(
      "href",
      "https://example.com/status",
    );
    await user.click(within(menu()).getByRole("button", { name: "Unpin localhost:5173/admin" }));
    expect(within(chips()!).queryByRole("link", { name: "localhost:5173/admin" })).toBeNull();
  });

  it("keeps a typed address and says why when the browser can't save the pin", async () => {
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    const input = within(menu()).getByRole("textbox", { name: "Link to pin" });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    try {
      await user.type(input, "localhost:5173{Enter}");
    } finally {
      setItem.mockRestore();
    }
    expect(within(menu()).getByRole("status")).toHaveTextContent("couldn't save the change");
    expect(input).toHaveValue("localhost:5173");
    expect(chips()).toBeNull();
  });

  it("says why a full session takes no more pins", async () => {
    for (let index = 0; index < MAX_PINNED_SESSION_LINKS; index++) {
      const target = `https://example.com/${index}`;
      pinSessionLink("conv-1", { kind: "url", target, label: `Pin ${index}` });
    }
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    expect(within(menu()).getByRole("button", { name: "Pin dashboard" })).toBeDisabled();
    await user.type(
      within(menu()).getByRole("textbox", { name: "Link to pin" }),
      "example.com/extra{Enter}",
    );
    expect(within(menu()).getByRole("status")).toHaveTextContent("Unpin a link to pin another");
  });

  it("lists nothing from another session's transcript while this one loads", async () => {
    // The store still holds conv-1's transcript as the composer switches to conv-2.
    const user = userEvent.setup();
    renderBar("conv-2");
    await user.click(menuButton());
    expect(within(menu()).queryByRole("region", { name: "Links" })).toBeNull();
    expect(within(menu()).queryByRole("region", { name: "Files" })).toBeNull();
  });

  it("keeps each session's pins apart and keeps them after the transcript changes", async () => {
    const user = userEvent.setup();
    const { unmount } = renderBar("conv-1");
    await user.click(menuButton());
    await user.click(within(menu()).getByRole("button", { name: "Pin dashboard" }));
    unmount();

    const second = renderBar("conv-2");
    expect(chips()).toBeNull();
    second.unmount();

    act(() => useChatStore.setState({ blocks: [] }));
    renderBar("conv-1");
    expect(within(chips()!).getByRole("link", { name: "dashboard" })).toBeInTheDocument();
  });

  it("shows pins without saying the session has nothing yet", async () => {
    useChatStore.setState({ blocks: [] });
    pinSessionLink("conv-1", { kind: "url", target: "https://example.com/", label: "Example" });
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    expect(within(menu()).getByRole("region", { name: "Links" })).toBeInTheDocument();
    expect(menu()).not.toHaveTextContent("Links and files the agent shares");
  });

  it("keeps a pin whose message scrolled out listed so it can be unpinned", async () => {
    useChatStore.setState({ blocks: [] });
    pinSessionLink("conv-1", { kind: "file", target: "/ws/docs/plan.md", label: "plan.md" });
    const user = userEvent.setup();
    renderBar();
    await user.click(menuButton());
    const files = within(menu()).getByRole("region", { name: "Files" });
    expect(within(files).getByTestId("session-links-pinned-row")).toHaveTextContent("plan.md");
    await user.click(within(files).getByRole("button", { name: "Unpin plan.md" }));
    expect(within(menu()).queryByRole("region", { name: "Files" })).toBeNull();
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
