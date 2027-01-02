// A pull request link in chat offers to link that PR to the chat's session, from
// its context menu and from ⌘K while it has focus. Rendered through the real chat
// markdown, menu, link host and attach store; the link mutation is stubbed.

import type * as IdentityModule from "@/lib/identity";
import type * as PullRequestRpcModule from "@/lib/pullRequestRpc";
import type * as AttachHooksModule from "@/hooks/useAttachSessionPullRequest";
import type * as SessionPullRequestsModule from "@/newPullRequestPage/hooks/useSessionPullRequests";
import type * as WorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as SandboxResumeModule from "@/hooks/useSandboxResume";
import type * as LinkAvailabilityModule from "@/shell/linkPullRequestAvailability";
import type * as PermissionsModule from "@/hooks/usePermissions";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { type PullRequestAssociation, pullRequestInfoQueryKey } from "@/hooks/usePullRequests";
import {
  AVAILABLE,
  type CommandAvailability,
  HIDDEN,
  unavailableBecause,
} from "@/store/paletteCommands";

const state = vi.hoisted(() => ({
  attach: vi.fn<(url: string) => Promise<string | undefined>>(),
  /** Each session a link was sent through, in order, as the mutation hook was asked for it. */
  attachedThrough: [] as string[],
  attachers: new Map<string, (url: string) => Promise<string | undefined>>(),
  access: { available: true } as CommandAvailability,
  /** The session's stored list; null while it hasn't loaded, or on a server that keeps none. */
  stored: [] as PullRequestAssociation[] | null,
  hostOffline: false,
  sandboxAsleep: false,
  sandboxResuming: false,
  pullRequestsV2: true,
  canChange: true,
  unlinkPending: false,
  unlink: vi.fn<(url: string) => Promise<unknown>>(),
}));

// Counts every read of a session's PR overview, the classic REST one and Pull Requests v2's.
const overviewReads = vi.hoisted(() => ({ count: 0 }));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) => {
  const actual = await importOriginal<typeof PullRequestRpcModule>();
  return {
    ...actual,
    readPullRequestRpc: ((...args: Parameters<typeof actual.readPullRequestRpc>) => {
      if (args[1] === "getPullRequest") overviewReads.count += 1;
      return actual.readPullRequestRpc(...args);
    }) as typeof actual.readPullRequestRpc,
  };
});
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    authenticatedFetch: (...args: Parameters<typeof actual.authenticatedFetch>) => {
      if (String(args[0]).includes("/resources/github")) overviewReads.count += 1;
      return actual.authenticatedFetch(...args);
    },
  };
});
vi.mock("@/hooks/useAttachSessionPullRequest", async (importOriginal) => ({
  ...(await importOriginal<typeof AttachHooksModule>()),
  // One stable mutation per session, so a test can tell which session a link went through.
  useAttachSessionPullRequest: (sessionId: string) => {
    let attach = state.attachers.get(sessionId);
    if (!attach) {
      attach = (url: string) => {
        state.attachedThrough.push(sessionId);
        return state.attach(url);
      };
      state.attachers.set(sessionId, attach);
    }
    return { mutateAsync: attach };
  },
  useSessionHostOffline: () => state.hostOffline,
}));
vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => state.pullRequestsV2 }));
vi.mock("@/shell/linkPullRequestAvailability", async (importOriginal) => ({
  ...(await importOriginal<typeof LinkAvailabilityModule>()),
  useLinkPullRequestAvailability: () => state.access,
}));
vi.mock("@/newPullRequestPage/hooks/useSessionPullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionPullRequestsModule>()),
  useSessionPullRequests: () => ({
    data: state.stored ? { prs: state.stored, synced: true } : undefined,
  }),
  useSessionUnlinkPending: () => state.unlinkPending,
  useUnlinkSessionPr: () => ({ mutateAsync: state.unlink }),
}));
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof PermissionsModule>()),
  useCanChangePullRequests: () => state.canChange,
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceChangedFilesModule>()),
  useWorkspaceAsleep: () => state.sandboxAsleep,
}));
vi.mock("@/hooks/useSandboxResume", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxResumeModule>()),
  useSandboxResume: () => ({ status: state.sandboxResuming ? "resuming" : "idle" }),
}));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
vi.mock("sonner", () => {
  const toast = Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() });
  return { toast };
});

import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { showToast } from "@/components/ui/toast";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { usePullRequestAttachStore } from "@/store/pullRequestAttach";
import { registeredPaletteCommands } from "@/test/paletteCommands";
import { toast } from "sonner";

import { pullRequestOpenIntentPreference } from "@/lib/pullRequestOpenDestination";
import { pullRequestPanelViewKey } from "../pullRequestPanelView";
import { SESSION_PULL_REQUEST_LIMIT_REASON } from "@/lib/sessionPullRequestMembership";
import { referenceQueryKey } from "@/lib/pullRequestReferences/useReferencedPullRequest";
import { sessionPullRequestsKey } from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { type FocusedPullRequestLink, focusedPullRequestLinkStore } from "./linkRequests";
import { ALREADY_LINKED_REASON, LINK_PENDING_REASON } from "./model";
import { REMOVAL_PENDING_REASON } from "../pullRequestCommands/model";
import { PullRequestLinkHost } from "./PullRequestLinkHost";
import { resetPullRequestIntentsForTests } from "@/store/sessionPullRequestIntents";
import { EXAMPLE_DEVICE_HOST, withPullRequestIntegrations } from "@/test/pullRequestIntegrations";

// Example Host stand-in hosts are recognized by name, as a build that registers Example Host does.
withPullRequestIntegrations({ namedCodeHosts: [EXAMPLE_DEVICE_HOST] });

const DEVICE_HOST_PR = "https://2.host.example.com/example-org/universe/pull/20002346";
const GITHUB_PR = "https://github.com/acme/app/pull/12";
const MESSAGE = `See [universe#20002346](${DEVICE_HOST_PR}), [the fix](${GITHUB_PR}) and [the docs](https://example.com/docs).`;

const openGithubTab = vi.fn();
const OTHER_MESSAGE = "Unrelated: [the other fix](https://github.com/acme/app/pull/99).";

function makeViewer(conversationId: string | undefined, openTab: () => void) {
  return {
    openFile: vi.fn(),
    openGithubTab: openTab,
    isChangedPath: () => false,
    conversationId,
    workspaceRoot: null,
    workspaceHome: null,
  };
}
// The shell's own context, as on /grid, where no session is routed.
const shellOpenGithubTab = vi.fn();
const SHELL_VIEWER = makeViewer(undefined, shellOpenGithubTab);
// Each chat's context: the routed chat's or a grid pane's. Module scope keeps values constant.
const otherPaneOpenGithubTab = vi.fn();
// A chat in the tabs sidebar, whose shell shows each pull request in its own tab.
const tabsShowPullRequests = vi.fn();
const tabsOpenGithubTab = vi.fn();
const VIEWERS: Record<
  string,
  ReturnType<typeof makeViewer> & {
    showPullRequests?: typeof tabsShowPullRequests;
    showsPullRequestTabs?: boolean;
  }
> = {
  conv_1: makeViewer("conv_1", openGithubTab),
  conv_2: makeViewer("conv_2", otherPaneOpenGithubTab),
  conv_tabs: {
    ...makeViewer("conv_tabs", tabsOpenGithubTab),
    showsPullRequestTabs: true,
    showPullRequests: tabsShowPullRequests,
  },
};

/** The shell hosts links; each chat sits in its own session's context, as AppShell and grid panes do. */
function renderChat(conversationId = "conv_1", otherPane?: string, message = MESSAGE) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (session: string) => (
    <QueryClientProvider client={client}>
      <FileViewerContext.Provider value={SHELL_VIEWER}>
        <PullRequestLinkHost />
        <FileViewerContext.Provider value={VIEWERS[session]}>
          <FilePathAwareMessageResponse>{message}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
        {otherPane && (
          <FileViewerContext.Provider value={VIEWERS[otherPane]}>
            <div data-testid="other-pane">
              <FilePathAwareMessageResponse>{OTHER_MESSAGE}</FilePathAwareMessageResponse>
            </div>
          </FileViewerContext.Provider>
        )}
      </FileViewerContext.Provider>
    </QueryClientProvider>
  );
  const view = render(tree(conversationId));
  return { client, showSession: (session: string) => view.rerender(tree(session)) };
}

const deviceHostLink = () => screen.getByRole("link", { name: /universe#20002346/ });
const githubLink = () => screen.getByRole("link", { name: /the fix/ });

async function openMenu(link: HTMLElement) {
  fireEvent.contextMenu(link);
  return screen.findByTestId("chat-pull-request-link-menu");
}

const menuItem = (name: string) => screen.getByRole("menuitem", { name: new RegExp(name) });

function deferred<Value>() {
  let resolve: (value: Value) => void = () => {};
  let reject: (error: unknown) => void = () => {};
  const promise = new Promise<Value>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  overviewReads.count = 0;
  pullRequestOpenIntentPreference.write("automatic");
  resetPullRequestIntentsForTests();
  state.attach.mockReset().mockImplementation(async (url) => url);
  state.attachedThrough = [];
  state.attachers.clear();
  state.access = AVAILABLE;
  state.stored = [];
  tabsShowPullRequests.mockClear();
  state.hostOffline = false;
  state.sandboxAsleep = false;
  state.sandboxResuming = false;
  state.pullRequestsV2 = true;
  state.canChange = true;
  state.unlinkPending = false;
  state.unlink.mockReset().mockResolvedValue({ prs: [] });
  openGithubTab.mockReset();
  shellOpenGithubTab.mockReset();
  otherPaneOpenGithubTab.mockReset();
  vi.mocked(showToast).mockReset();
  vi.mocked(toast).mockReset();
  vi.mocked(toast.error).mockReset();
  usePullRequestAttachStore.setState({ attempts: {}, lastAttached: null });
});

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");

afterEach(() => {
  cleanup();
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
});

describe("a chat PR link's menu", () => {
  it.each([
    ["Example Host", deviceHostLink, "Example Host"],
    ["github.com", githubLink, "GitHub"],
  ])(
    "offers linking and copying for a %s PR, whose click opens it there",
    async (_host, link, label) => {
      renderChat();
      await openMenu(link());
      for (const item of ["Link to this session", `Copy ${label} link`]) {
        expect(menuItem(item)).toBeVisible();
      }
      expect(menuItem("Link to this session")).not.toHaveAttribute("aria-disabled");
      expect(screen.queryByRole("menuitem", { name: new RegExp(`Open on ${label}`) })).toBeNull();
    },
  );

  it("leaves every link with the platform's own menu without Pull Requests v2", () => {
    state.pullRequestsV2 = false;
    renderChat();
    for (const link of [githubLink(), deviceHostLink()]) {
      expect(fireEvent.contextMenu(link)).toBe(true);
    }
    expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
  });

  it("keeps a file link's own menu beside a PR link's, each link with one", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <PullRequestLinkHost />
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse>
            {`Fixed in [the fix](${GITHUB_PR}), see [the config](/repo/app.ts).`}
          </FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    fireEvent.contextMenu(screen.getByText("the config"));
    expect(await screen.findByRole("menuitem", { name: "Copy path" })).toBeVisible();
    expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await openMenu(githubLink());
    expect(screen.getAllByRole("menu")).toHaveLength(1);
    expect(menuItem("Link to this session")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: "Copy path" })).toBeNull();
  });

  it("does not observe the session's PR info for ordinary web links", () => {
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse>
            {"[Docs](https://example.com/docs)"}
          </FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByRole("link", { name: "Docs" })).toBeVisible();
    const info = client.getQueryCache().find({ queryKey: pullRequestInfoQueryKey("conv_1") });
    expect(info?.getObserversCount() ?? 0).toBe(0);
  });

  it("leaves other links with the platform's own menu", () => {
    renderChat();
    // Nothing claims the event, so the browser or desktop shell shows its menu.
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: "the docs" }))).toBe(true);
    expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
  });

  it("claims a PR link's right-click for its menu, and keeps the link's address", () => {
    renderChat();
    expect(githubLink()).toHaveAttribute("href", GITHUB_PR);
    expect(fireEvent.contextMenu(githubLink())).toBe(false);
  });

  it("links the PR, then opens the Pull Requests tab on it", async () => {
    const { client } = renderChat();
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    expect(state.attach).toHaveBeenCalledWith(GITHUB_PR);
    expect(state.attachedThrough).toEqual(["conv_1"]);
    expect(openGithubTab).toHaveBeenCalledTimes(1);
    // A panel that mounts now opens on the new PR, not on its last view.
    expect(client.getQueryData(pullRequestPanelViewKey("conv_1"))).toEqual({
      selected: GITHUB_PR,
      showingDetails: true,
      subtab: "summary",
    });
    expect(usePullRequestAttachStore.getState().lastAttached).toEqual({
      sessionId: "conv_1",
      url: GITHUB_PR,
    });
  });

  it("links a side chat's PR to the side chat's own session", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <PullRequestLinkHost />
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <ConversationScopeContext.Provider value="conv_side">
            <FilePathAwareMessageResponse>{MESSAGE}</FilePathAwareMessageResponse>
          </ConversationScopeContext.Provider>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    // The link went through the side chat's own session, never the parent's.
    expect(state.attachedThrough).toEqual(["conv_side"]);
    expect(usePullRequestAttachStore.getState().lastAttached).toEqual({
      sessionId: "conv_side",
      url: GITHUB_PR,
    });
  });

  it("says why linking failed, with the message from where it was checked", async () => {
    state.attach.mockRejectedValue(
      new Error("Your certificate expired. Renew it, then try again."),
    );
    renderChat();
    await openMenu(deviceHostLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Couldn’t link example-org/universe#20002346", {
        description: "Your certificate expired. Renew it, then try again.",
      }),
    );
    expect(showToast).not.toHaveBeenCalled();
    expect(openGithubTab).not.toHaveBeenCalled();
  });

  it("doesn't report the picker's earlier failure as its own", async () => {
    // The picker failed for this session before; this link succeeds.
    usePullRequestAttachStore.setState({
      attempts: { conv_1: { id: 99, status: "failed", draft: "#7", message: "GitHub said no." } },
    });
    renderChat();
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("names a PR the session already links, by host, repository and number, to a viewer who can't remove it", async () => {
    state.canChange = false;
    state.stored = [
      {
        url: "https://github.com/ACME/app/pull/12",
        host: "github.com",
        repository: "ACME/app",
        number: 12,
        relationship: "attached",
      },
    ];
    renderChat();
    await openMenu(githubLink());
    const item = menuItem("Link to this session");
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription(ALREADY_LINKED_REASON);
    fireEvent.click(item);
    expect(state.attach).not.toHaveBeenCalled();
  });

  describe("on a PR the session links", () => {
    // Stored as the server lists it, in other case than the chat's link.
    const linked: PullRequestAssociation = {
      url: "https://github.com/ACME/app/pull/12",
      host: "github.com",
      repository: "ACME/app",
      number: 12,
      relationship: "attached",
    };
    beforeEach(() => {
      state.stored = [linked];
    });
    // The stored list as the app has it cached, where every reader of the session's PRs finds it.
    const renderLinked = () => {
      const view = renderChat();
      act(() => {
        view.client.setQueryData(sessionPullRequestsKey("conv_1"), { synced: true, prs: [linked] });
      });
      return view;
    };

    it("ends with removing it from the session, after a separator, and offers no linking", async () => {
      renderLinked();
      const menu = await openMenu(githubLink());
      expect(screen.queryByRole("menuitem", { name: /Link to this session/ })).toBeNull();
      const entries = [...menu.querySelectorAll('[role="menuitem"], [role="separator"]')];
      expect(entries.at(-1)).toHaveAccessibleName("Remove from this session");
      expect(entries.at(-2)).toHaveAttribute("role", "separator");
      expect(menuItem("Remove from this session")).not.toHaveAttribute("aria-disabled");
    });

    it.each([
      ["online", false],
      ["offline", true],
    ])(
      "removes the PR by the URL the session stores, and says so, with the host %s",
      async (_label, offline) => {
        state.hostOffline = offline;
        renderLinked();
        await openMenu(githubLink());
        expect(menuItem("Remove from this session")).not.toHaveAttribute("aria-disabled");
        fireEvent.click(menuItem("Remove from this session"));
        await waitFor(() =>
          expect(showToast).toHaveBeenCalledWith("Removed acme/app#12 from this session"),
        );
        expect(state.unlink).toHaveBeenCalledWith(linked.url);
        expect(state.attach).not.toHaveBeenCalled();
      },
    );

    it("says why a removal failed", async () => {
      state.unlink.mockRejectedValue(new Error("The session's host is offline."));
      renderLinked();
      await openMenu(githubLink());
      fireEvent.click(menuItem("Remove from this session"));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith("Couldn’t remove acme/app#12", {
          description: "The session's host is offline.",
        }),
      );
    });

    it("waits while another removal from the session is under way", async () => {
      state.unlinkPending = true;
      renderLinked();
      await openMenu(githubLink());
      const item = menuItem("Remove from this session");
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription(REMOVAL_PENDING_REASON);
      fireEvent.click(item);
      expect(state.unlink).not.toHaveBeenCalled();
    });

    it("isn't offered to someone who can't change the session's pull requests", async () => {
      state.canChange = false;
      renderLinked();
      await openMenu(githubLink());
      expect(screen.queryByRole("menuitem", { name: /Remove from this session/ })).toBeNull();
    });

    it("is offered in ⌘K while the link has focus, in place of linking it", async () => {
      renderLinked();
      act(() => githubLink().focus());
      await waitFor(() =>
        expect(registeredPaletteCommands().map((command) => command.label)).toContain(
          "Remove #12 from this session",
        ),
      );
      expect(
        registeredPaletteCommands().find((command) => command.label === "Link #12 to this session"),
      ).toBeUndefined();
    });

    it("removes the PR by the URL the session's live info names, before its stored list loads", async () => {
      state.stored = null;
      const { client } = renderChat();
      act(() => {
        client.setQueryData(["pr-page-github-info", "conv_1"], {
          object: "session.github.info",
          tracking_available: true,
          prs: [linked],
        });
      });
      await openMenu(githubLink());
      fireEvent.click(menuItem("Remove from this session"));
      await waitFor(() => expect(state.unlink).toHaveBeenCalledWith(linked.url));
    });

    it("waits while linking it is still being checked", async () => {
      usePullRequestAttachStore.setState({
        attempts: { conv_1: { id: 1, status: "pending", draft: "", url: GITHUB_PR } },
      });
      renderLinked();
      await openMenu(githubLink());
      const item = menuItem("Remove from this session");
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription(LINK_PENDING_REASON);
      fireEvent.click(item);
      expect(state.unlink).not.toHaveBeenCalled();
    });
  });

  it("offers no removal for a PR the session doesn't link", async () => {
    renderChat();
    await openMenu(githubLink());
    expect(menuItem("Link to this session")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: /Remove from this session/ })).toBeNull();
  });

  it("still links a PR only the host's raw rows name, once the server's synced list lacks it", async () => {
    // A server that couldn't store the host's report answers info with the host's raw rows.
    const { client } = renderChat();
    act(() =>
      client.setQueryData(["pr-page-github-info", "conv_1"], {
        object: "session.github.info",
        tracking_available: true,
        prs: [
          {
            url: GITHUB_PR,
            host: "github.com",
            repository: "acme/app",
            number: 12,
            relationship: "worked_on",
          },
        ],
      }),
    );
    await openMenu(githubLink());
    expect(menuItem("Link to this session")).not.toHaveAttribute("aria-disabled");
  });

  it("says the session is full at 50 linked pull requests", async () => {
    state.stored = Array.from({ length: 50 }, (_, index) => ({
      url: `https://github.com/acme/app/pull/${1000 + index}`,
      host: "github.com",
      repository: "acme/app",
      number: 1000 + index,
      relationship: "attached" as const,
    }));
    renderChat();
    await openMenu(githubLink());
    const item = menuItem("Link to this session");
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription(SESSION_PULL_REQUEST_LIMIT_REASON);
  });

  it("still links a PR only inferred from the session's branch", async () => {
    state.stored = [
      {
        url: GITHUB_PR,
        host: "github.com",
        repository: "acme/app",
        number: 12,
        relationship: "inferred",
      },
    ];
    renderChat();
    await openMenu(githubLink());
    expect(menuItem("Link to this session")).not.toHaveAttribute("aria-disabled");
  });

  it("waits while another link to the session is in progress", async () => {
    usePullRequestAttachStore.setState({
      attempts: { conv_1: { id: 1, status: "pending", draft: "" } },
    });
    renderChat();
    await openMenu(githubLink());
    expect(menuItem("Link to this session")).toHaveAccessibleDescription(LINK_PENDING_REASON);
  });

  it.each([
    [
      "without edit access",
      unavailableBecause("You need edit access to link pull requests."),
      true,
    ],
    ["without a session to link to", HIDDEN, false],
  ])("follows who may link PRs %s", async (_label, access, listed) => {
    state.access = access;
    renderChat();
    await openMenu(githubLink());
    if (listed) {
      expect(menuItem("Link to this session")).toHaveAccessibleDescription(
        "You need edit access to link pull requests.",
      );
    } else {
      expect(screen.queryByRole("menuitem", { name: /Link to this session/ })).toBeNull();
    }
    // Opening and copying don't need the session.
    expect(menuItem("Copy GitHub link")).toBeVisible();
  });

  describe("while the session's host is offline", () => {
    beforeEach(() => {
      state.hostOffline = true;
    });

    it.each([
      [
        "the host is disconnected",
        false,
        false,
        "To link a PR, please reconnect the session’s host.",
      ],
      ["the sandbox is asleep", true, false, "To link a PR, resume the session’s sandbox."],
      [
        "the sandbox is resuming",
        true,
        true,
        "The sandbox is resuming. You can link a PR once it’s back.",
      ],
    ])("says the host must verify a link when %s", async (_label, asleep, resuming, reason) => {
      state.sandboxAsleep = asleep;
      state.sandboxResuming = resuming;
      renderChat();
      await openMenu(githubLink());
      expect(menuItem("Link to this session")).toHaveAccessibleDescription(reason);
    });
  });

  it("offers the PR's title and branch to copy where the session's overview has them", async () => {
    const { client } = renderChat();
    act(() => {
      client.setQueryData(["pr-page-github-info", "conv_1"], {
        object: "session.github.info",
        available: true,
        dispatched_at: 1,
        pr: {
          url: GITHUB_PR,
          number: 12,
          title: "Teach the parser to strip input",
          state: "OPEN",
          is_draft: false,
          head_ref: "strip-input",
        },
      });
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await openMenu(githubLink());
    fireEvent.click(menuItem("Copy title"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("Teach the parser to strip input"));
    await openMenu(githubLink());
    fireEvent.click(menuItem("Copy branch name"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("strip-input"));
    // ⌘K names the focused link's PR by its title too.
    act(() => githubLink().focus());
    expect(registeredPaletteCommands().map((command) => command.label)).toEqual(
      expect.arrayContaining([
        "Open #12 Teach the parser to strip input on GitHub",
        "Copy branch name of #12 Teach the parser to strip input",
      ]),
    );
    // Nothing went out to read the session's PR data for it.
    expect(client.isFetching()).toBe(0);
    expect(overviewReads.count).toBe(0);
  });

  it("offers the title the session's stored list has", async () => {
    const { client } = renderChat();
    act(() => {
      client.setQueryData(sessionPullRequestsKey("conv_1"), {
        synced: true,
        prs: [{ url: GITHUB_PR, number: 12, title: "Stored title", relationship: "attached" }],
      });
    });
    await openMenu(githubLink());
    expect(menuItem("Copy title")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: /Copy branch name/ })).toBeNull();
  });

  it("offers the title its card read, and no branch, for a PR the session doesn't have", async () => {
    const { client } = renderChat();
    act(() => {
      client.setQueryData(referenceQueryKey(GITHUB_PR, "conv_1"), {
        kind: "found",
        pr: {
          url: GITHUB_PR,
          number: 12,
          title: "Split words",
          state: "OPEN",
          is_draft: false,
          repository: "acme/app",
          updated_at: null,
        },
        readAt: 1,
      });
    });
    await openMenu(githubLink());
    expect(menuItem("Copy title")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: /Copy branch name/ })).toBeNull();
  });

  it("offers neither while nothing has read the PR", async () => {
    renderChat();
    await openMenu(githubLink());
    expect(screen.queryByRole("menuitem", { name: /Copy title/ })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /Copy branch name/ })).toBeNull();
  });

  it.each([
    ["Omnigent", "Open on GitHub", "Open in workspace sidebar", "omnigent"],
    ["GitHub", "Open in workspace sidebar", "Open on GitHub", "github"],
    ["GitHub by Automatic", "Open in workspace sidebar", "Open on GitHub", "automatic"],
  ] as const)(
    "with clicks opening in %s, leads with %s and leaves out %s",
    async (_setting, first, duplicate, intent) => {
      pullRequestOpenIntentPreference.write(intent);
      renderChat("conv_tabs");
      await openMenu(githubLink());
      expect(screen.getAllByRole("menuitem")[0]).toHaveTextContent(first);
      expect(screen.queryByRole("menuitem", { name: new RegExp(duplicate) })).toBeNull();
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
        first,
        "Link to this session",
        "Copy GitHub link",
        "Copy pull request number",
      ]);
    },
  );

  it("opens a PR address written as code where the user chose, with the chat's menu", async () => {
    pullRequestOpenIntentPreference.write("omnigent");
    renderChat("conv_tabs", undefined, `Review \`${GITHUB_PR}\``);
    const link = screen.getByRole("link", { name: GITHUB_PR });

    fireEvent.click(link);
    expect(tabsShowPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: GITHUB_PR },
      expect.anything(),
    );
    await openMenu(link);
    expect(screen.getAllByRole("menuitem")[0]).toHaveTextContent("Open on GitHub");
  });

  it("follows a change to where clicks open while the menu is open", async () => {
    pullRequestOpenIntentPreference.write("github");
    renderChat("conv_tabs");
    await openMenu(githubLink());
    act(() => void pullRequestOpenIntentPreference.write("omnigent"));
    expect(screen.getAllByRole("menuitem")[0]).toHaveTextContent("Open on GitHub");
    expect(screen.queryByRole("menuitem", { name: /Open in workspace sidebar/ })).toBeNull();
  });

  it("opens the PR in the workspace sidebar from the menu where clicks open it on GitHub", async () => {
    pullRequestOpenIntentPreference.write("github");
    renderChat("conv_tabs");
    await openMenu(githubLink());
    fireEvent.click(menuItem("Open in workspace sidebar"));
    expect(tabsShowPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: GITHUB_PR },
      { classic: "stay" },
    );
  });

  it("offers no other place where the sidebar doesn't show pull request tabs", async () => {
    pullRequestOpenIntentPreference.write("omnigent");
    renderChat();
    await openMenu(githubLink());
    expect(screen.queryByRole("menuitem", { name: /Open in workspace sidebar/ })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /Open on GitHub/ })).toBeNull();
    expect(screen.getAllByRole("menuitem")[0]).toHaveTextContent("Link to this session");
  });

  it("shows the linked pull request itself in the tabs sidebar, even with several linked", async () => {
    state.stored = [
      { url: "https://github.com/acme/app/pull/7" } as PullRequestAssociation,
      { url: "https://github.com/acme/app/pull/8" } as PullRequestAssociation,
    ];
    renderChat("conv_tabs");
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    expect(tabsShowPullRequests).toHaveBeenCalledTimes(1);
    expect(tabsShowPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: GITHUB_PR },
      { classic: "open" },
    );
    expect(tabsOpenGithubTab).not.toHaveBeenCalled();
  });

  it("opens the Pull Requests tab of the grid pane the link is in", async () => {
    // /grid: the shell routes no session; two panes show their own chats.
    renderChat("conv_1", "conv_2");
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    expect(state.attach).toHaveBeenCalledWith(GITHUB_PR);
    expect(state.attachedThrough).toEqual(["conv_1"]);
    expect(openGithubTab).toHaveBeenCalledTimes(1);
    expect(otherPaneOpenGithubTab).not.toHaveBeenCalled();
    expect(shellOpenGithubTab).not.toHaveBeenCalled();
  });

  it("doesn't run a finished link again when the shell mounts anew", async () => {
    renderChat();
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    await waitFor(() => expect(showToast).toHaveBeenCalledTimes(1));
    cleanup();
    renderChat();
    await act(async () => {});
    expect(state.attach).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledTimes(1);
  });

  it("finishes a link in the session it started in after the user moves on", async () => {
    const linking = deferred<string | undefined>();
    state.attach.mockReturnValue(linking.promise);
    const { client, showSession } = renderChat("conv_1");
    await openMenu(githubLink());
    fireEvent.click(menuItem("Link to this session"));
    expect(state.attach).toHaveBeenCalledTimes(1);
    // The user switches to another session while the host answers.
    showSession("conv_2");
    await act(async () => linking.resolve(GITHUB_PR));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    // The first session's panel opens on it next time; this one's tab isn't opened for it.
    expect(client.getQueryData(pullRequestPanelViewKey("conv_1"))).toMatchObject({
      selected: GITHUB_PR,
    });
    expect(client.getQueryData(pullRequestPanelViewKey("conv_2"))).toBeUndefined();
    expect(openGithubTab).not.toHaveBeenCalled();
    expect(otherPaneOpenGithubTab).not.toHaveBeenCalled();
    expect(shellOpenGithubTab).not.toHaveBeenCalled();
  });
});

describe("a chat PR link on a GitHub Enterprise host", () => {
  const ENTERPRISE_PR = "https://git.example.com/acme/app/pull/5";
  const UNKNOWN_HOST_PR = "https://git.other.example/acme/app/pull/6";
  const enterpriseMessage = `See [the enterprise fix](${ENTERPRISE_PR}) and [the other fix](${UNKNOWN_HOST_PR}).`;

  function renderEnterpriseChat(linked: readonly Partial<PullRequestAssociation>[]) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // What the session's PR info read already holds; the link reads nothing itself.
    client.setQueryData(pullRequestInfoQueryKey("conv_1"), { prs: linked });
    render(
      <QueryClientProvider client={client}>
        <PullRequestLinkHost />
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse>{enterpriseMessage}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    return client;
  }

  it("gets the menu where the session has a PR on that host", async () => {
    renderEnterpriseChat([
      {
        url: "https://git.example.com/acme/app/pull/3",
        host: "git.example.com",
        provider: "github",
      },
    ]);
    await openMenu(screen.getByRole("link", { name: /the enterprise fix/ }));
    expect(menuItem("Link to this session")).toBeVisible();
  });

  it("gets the menu for a bare #N resolved from the session's stored Enterprise PR", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(pullRequestInfoQueryKey("conv_1"), {
      prs: [
        {
          url: ENTERPRISE_PR,
          host: "git.example.com",
          repository: "acme/app",
          number: 5,
          provider: "github",
          relationship: "attached",
        },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse linkPullRequestRefs>
            Fixed in #5.
          </FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const link = await screen.findByRole("link", { name: /#5/ });
    expect(link).toHaveAttribute("href", ENTERPRISE_PR);
    await openMenu(link);
    expect(menuItem("Link to this session")).toBeVisible();
  });

  it("gets the menu for each number of a PRs 5 and 7 mention, linked or by its repo's range", async () => {
    state.stored = [
      {
        url: ENTERPRISE_PR,
        host: "git.example.com",
        repository: "acme/app",
        number: 5,
        relationship: "attached",
      },
    ];
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(pullRequestInfoQueryKey("conv_1"), {
      prs: [
        {
          url: ENTERPRISE_PR,
          host: "git.example.com",
          repository: "acme/app",
          number: 5,
          provider: "github",
          relationship: "attached",
        },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <PullRequestLinkHost />
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse linkPullRequestRefs>
            Fixed in PRs 5 and 7.
          </FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const linked = await screen.findByRole("link", { name: "5" });
    expect(linked).toHaveAttribute("href", ENTERPRISE_PR);
    const nearby = screen.getByRole("link", { name: "7" });
    expect(nearby).toHaveAttribute("href", "https://git.example.com/acme/app/pull/7");
    await openMenu(linked);
    expect(menuItem("Remove from this session")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: /Link to this session/ })).toBeNull();
    fireEvent.keyDown(screen.getByTestId("chat-pull-request-link-menu"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull());
    await openMenu(nearby);
    expect(menuItem("Link to this session")).not.toHaveAttribute("aria-disabled");
  });

  it("keeps the platform's menu on a host the session has no PR on", () => {
    renderEnterpriseChat([
      {
        url: "https://git.example.com/acme/app/pull/3",
        host: "git.example.com",
        provider: "github",
      },
    ]);
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: /the other fix/ }))).toBe(true);
    expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
  });

  it("doesn't take a host for GitHub when the session's PR there is another provider's", () => {
    renderEnterpriseChat([
      {
        url: "https://git.example.com/acme/app/pull/3",
        host: "git.example.com",
        provider: "gitlab",
      },
    ]);
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: /the enterprise fix/ }))).toBe(
      true,
    );
    expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
  });

  it("keeps the platform's menu while the session's PRs aren't read yet", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse>{enterpriseMessage}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: /the enterprise fix/ }))).toBe(
      true,
    );
    // Reading the hosts started no read of its own.
    expect(
      client.getQueryCache().find({ queryKey: pullRequestInfoQueryKey("conv_1") })?.state
        .fetchStatus ?? "idle",
    ).toBe("idle");
  });
});

describe("a focused chat PR link in ⌘K", () => {
  it("offers nothing while the reply around it streams in, then the same link again", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const chat = (text: string) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={VIEWERS.conv_1}>
          <FilePathAwareMessageResponse>{text}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const view = render(chat(MESSAGE));
    act(() => githubLink().focus());
    const focused = focusedPullRequestLinkStore.getState().target;
    expect(focused?.url).toBe(GITHUB_PR);
    const seen: (FocusedPullRequestLink | null)[] = [];
    const unsubscribe = focusedPullRequestLinkStore.subscribe((focusedLink) => {
      seen.push(focusedLink.target);
    });
    try {
      view.rerender(chat(`${MESSAGE} More text is streaming`));
      view.rerender(chat(`${MESSAGE} More text is streaming in.`));
      // Once it settles, the link, still focused, is ⌘K's target again with no new focus event.
      await waitFor(() => expect(focusedPullRequestLinkStore.getState().target).toEqual(focused));
    } finally {
      unsubscribe();
    }
    expect(githubLink()).toHaveFocus();
    // While the text was still coming in, ⌘K had no actions for the link, whose URL may change,
    // and nothing else ever took its place.
    expect(seen).toContain(null);
    expect(seen.every((target) => target === null || target.url === GITHUB_PR)).toBe(true);
  });

  const linkCommand = () =>
    registeredPaletteCommands().find((command) => command.label === "Link #12 to this session");

  it("offers the link's actions while it has focus, and runs them for its session", async () => {
    renderChat();
    expect(linkCommand()).toBeUndefined();
    act(() => githubLink().focus());
    await waitFor(() => expect(linkCommand()).toBeDefined());
    expect(registeredPaletteCommands().map((command) => command.label)).toEqual(
      expect.arrayContaining(["Open #12 on GitHub", "Copy GitHub link to #12"]),
    );
    act(() => linkCommand()!.run());
    await waitFor(() => expect(showToast).toHaveBeenCalledWith("Linked acme/app#12"));
    expect(state.attach).toHaveBeenCalledWith(GITHUB_PR);
    expect(state.attachedThrough).toEqual(["conv_1"]);
  });

  it("greys the command out with the menu's reason for a viewer who can't remove the PR", async () => {
    state.canChange = false;
    state.stored = [
      {
        url: GITHUB_PR,
        host: "github.com",
        repository: "acme/app",
        number: 12,
        relationship: "created",
      },
    ];
    renderChat();
    act(() => githubLink().focus());
    await waitFor(() =>
      expect(linkCommand()?.availability).toEqual(unavailableBecause(ALREADY_LINKED_REASON)),
    );
  });

  it("in the tabs sidebar, offers Open in the workspace sidebar, which closes ⌘K before it runs", async () => {
    renderChat("conv_tabs");
    act(() => githubLink().focus());
    const open = () =>
      registeredPaletteCommands().find(
        (command) => command.label === "Open #12 in the workspace sidebar",
      );
    await waitFor(() => expect(open()).toBeDefined());
    expect(open()!.movesFocus).toBe(true);
    act(() => open()!.run());
    expect(tabsShowPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: GITHUB_PR },
      { classic: "stay" },
    );
  });

  it("offers no workspace sidebar command where the sidebar doesn't show pull request tabs", async () => {
    renderChat();
    act(() => githubLink().focus());
    await waitFor(() => expect(linkCommand()).toBeDefined());
    expect(
      registeredPaletteCommands().some((command) => command.label.includes("workspace sidebar")),
    ).toBe(false);
  });

  it("follows the chat's sidebar design while the link keeps focus, both ways", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const designs = {
      tabs: { ...VIEWERS.conv_tabs, showsPullRequestTabs: true },
      classic: { ...VIEWERS.conv_tabs, showsPullRequestTabs: false },
    };
    const tree = (showsPullRequestTabs: boolean) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={SHELL_VIEWER}>
          <PullRequestLinkHost />
          <FileViewerContext.Provider value={designs[showsPullRequestTabs ? "tabs" : "classic"]}>
            <FilePathAwareMessageResponse>{MESSAGE}</FilePathAwareMessageResponse>
          </FileViewerContext.Provider>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const open = () =>
      registeredPaletteCommands().find(
        (command) => command.label === "Open #12 in the workspace sidebar",
      );
    const view = render(tree(false));
    act(() => githubLink().focus());
    await waitFor(() => expect(linkCommand()).toBeDefined());
    expect(open()).toBeUndefined();
    // Classic to Tabs, with the same link still focused.
    view.rerender(tree(true));
    await waitFor(() => expect(open()).toBeDefined());
    // Tabs to Classic: the row goes rather than doing nothing.
    view.rerender(tree(false));
    await waitFor(() => expect(open()).toBeUndefined());
    expect(linkCommand()).toBeDefined();
  });

  it("lets the link go once focus moves elsewhere", async () => {
    renderChat();
    const elsewhere = document.createElement("button");
    document.body.append(elsewhere);
    act(() => githubLink().focus());
    await waitFor(() => expect(linkCommand()).toBeDefined());
    act(() => elsewhere.focus());
    await waitFor(() => expect(linkCommand()).toBeUndefined());
    elsewhere.remove();
  });
});
