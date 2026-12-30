// A PR link in a session's chat, with Pull Requests v2, shows the PR's status and a hover card
// read through the session's host, around the chat's own PR menu. Rendered through the real chat
// markdown and reference scope; the host's lookup and method check are stubbed.

import type * as IdentityModule from "@/lib/identity";
import type * as PullRequestRpcModule from "@/lib/pullRequestRpc";
import type * as SessionPullRequestsModule from "@/newPullRequestPage/hooks/useSessionPullRequests";
import type * as LinkBehaviorModule from "@/shell/pullRequestLinks/chatPullRequestLinkBehavior";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useEffect } from "react";

const host = vi.hoisted(() => ({
  pullRequestsV2: true,
  serves: true,
  behaviorReads: 0,
  // What Automatic gives, as the server's `pull_request_open_in_omnigent` policy would.
  automatic: "omnigent" as "omnigent" | "github",
  lookups: [] as { session: string; url: string; answer: (data: unknown) => void }[],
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
vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => host.pullRequestsV2 }));
// The app mounts the sidebar's data above every chat; this test doesn't, so the session owns its PRs.
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useCanChangePullRequests: () => true,
}));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestMethodServed: (_session: string, method: string) =>
    host.serves && method === "lookupPullRequest",
}));
vi.mock("@/lib/githubAutomaticReads", () => ({
  useAutomaticReadsAllowed: () => true,
  automaticReadsAllowed: () => true,
}));
vi.mock("@/lib/pullRequestReferences/nearViewport", () => ({
  useHasBeenNearViewport: () => true,
}));
vi.mock("@/lib/hostPullRequestReads", () => ({
  readPullRequestLookupOnHost: (session: string, url: string) =>
    new Promise((resolve) => {
      host.lookups.push({ session, url, answer: resolve });
    }),
}));
vi.mock("@/lib/pullRequestOpenDestination", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestOpenPolicy: () => host.automatic,
}));
vi.mock("@/shell/pullRequestLinks/chatPullRequestLinkBehavior", async (importOriginal) => {
  const actual = await importOriginal<typeof LinkBehaviorModule>();
  return {
    ...actual,
    useChatPullRequestLinkBehavior: (
      ...args: Parameters<typeof actual.useChatPullRequestLinkBehavior>
    ) => {
      host.behaviorReads += 1;
      return actual.useChatPullRequestLinkBehavior(...args);
    },
  };
});
vi.mock("@/newPullRequestPage/hooks/useSessionPullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionPullRequestsModule>()),
  useSessionPullRequests: () => ({ data: { prs: [], synced: true } }),
}));

import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { sessionPullRequestsKey } from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { FileViewerContext } from "@/shell/FileViewerContext";

import { PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY } from "@/lib/pullRequestOpenDestination";
import { referenceQueryKey } from "@/lib/pullRequestReferences/useReferencedPullRequest";

import { focusedPullRequestLinkStore } from "@/shell/pullRequestLinks/linkRequests";
import { ChatPullRequestReferenceScope } from "./ChatPullRequestReferenceScope";

const PR_URL = "https://github.com/acme/app/pull/12";
const MESSAGE = `I opened [the fix](${PR_URL}).`;
const FOUND = {
  url: PR_URL,
  number: 12,
  title: "Teach the parser to strip input",
  state: "OPEN",
  is_draft: false,
  repository: "acme/app",
  updated_at: null,
};

const viewer = {
  openFile: vi.fn(),
  openGithubTab: vi.fn(),
  isChangedPath: () => false,
  conversationId: "conv_1",
  workspaceRoot: null,
  workspaceHome: null,
};

let queryClient: QueryClient;

interface ChatOptions {
  scoped?: boolean;
  sideChat?: string;
  chatText?: boolean;
  chatViewer?: typeof viewer;
  /** The reply is still streaming in. */
  streaming?: boolean;
  text?: string;
}

/**
 * A session's chat, in its reference scope unless `scoped` is false; a side chat's in its own.
 * `chatText` renders it as the chat's own text, which links its PR references.
 */
function chatElement({
  scoped = true,
  sideChat,
  chatText = false,
  chatViewer = viewer,
  streaming = false,
  text = MESSAGE,
}: ChatOptions = {}) {
  const message = (
    <FilePathAwareMessageResponse linkPullRequestRefs={chatText} isStreaming={streaming}>
      {text}
    </FilePathAwareMessageResponse>
  );
  const chat = sideChat ? (
    <ConversationScopeContext.Provider value={sideChat}>
      <ChatPullRequestReferenceScope sessionId={sideChat}>{message}</ChatPullRequestReferenceScope>
    </ConversationScopeContext.Provider>
  ) : scoped ? (
    <ChatPullRequestReferenceScope sessionId="conv_1">{message}</ChatPullRequestReferenceScope>
  ) : (
    message
  );
  return (
    <QueryClientProvider client={queryClient}>
      <FileViewerContext.Provider value={chatViewer}>{chat}</FileViewerContext.Provider>
    </QueryClientProvider>
  );
}

function renderChat(options: ChatOptions = {}) {
  return render(chatElement(options));
}

async function answer(data: unknown) {
  await waitFor(() => expect(host.lookups).toHaveLength(1));
  await act(async () => host.lookups[0]!.answer(data));
}

beforeEach(() => {
  overviewReads.count = 0;
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  Object.assign(host, {
    pullRequestsV2: true,
    serves: true,
    behaviorReads: 0,
    automatic: "omnigent",
    lookups: [],
  });
});

afterEach(async () => {
  cleanup();
  await act(async () => {
    for (const lookup of host.lookups) lookup.answer(null);
  });
  queryClient.clear();
});

describe("a chat PR link's hover card", () => {
  it("shows the PR's status and card, read once through the session's host", async () => {
    const user = userEvent.setup();
    renderChat();
    await answer(FOUND);
    expect(host.lookups.map(({ session, url }) => [session, url])).toEqual([["conv_1", PR_URL]]);

    const link = await screen.findByRole("link", {
      name: "the fix, Open: Teach the parser to strip input",
    });
    expect(link).toHaveAttribute("data-pull-request-state", "open");
    expect(link).toHaveAttribute("href", PR_URL);
    expect(link).toHaveTextContent(/^the fix$/);

    await user.tab();
    const card = await screen.findByTestId("pull-request-reference-card");
    expect(within(card).getByText("Teach the parser to strip input")).toBeInTheDocument();
    expect(within(card).getByLabelText("Pull request status: Open")).toBeInTheDocument();
    // Without pull request tabs in this chat's sidebar, a click already opens it on GitHub.
    expect(within(card).queryByRole("button")).toBeNull();
  });

  /** The session's PR as its overview read it, sent at `dispatchedAt`. */
  const overview = (state: string, dispatchedAt: number) => ({
    object: "session.github.info",
    available: true,
    dispatched_at: dispatchedAt,
    pr: { url: PR_URL, number: 12, title: FOUND.title, state, is_draft: false, head_ref: "fix" },
  });
  /** The session's stored list, its PR's state fetched `checkedAgoMs` ago. */
  const stored = (state: string, checkedAgoMs = 60_000) => ({
    synced: true,
    prs: [
      {
        url: PR_URL,
        host: "github.com",
        repository: "acme/app",
        number: 12,
        title: FOUND.title,
        relationship: "attached",
        state,
        is_draft: false,
        state_checked_at: (Date.now() - checkedAgoMs) / 1000,
      },
    ],
  });
  /** Waits out a tick, so a lookup or read that would go out has. */
  const settle = () =>
    act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
    });

  it.each([
    ["the main chat's overview", "conv_1", undefined],
    ["a side chat's overview", "side_1", "side_1"],
  ])(
    "shows a PR %s already has, with no lookup and no read of its own",
    async (_name, session, sideChat) => {
      const user = userEvent.setup();
      queryClient.setQueryData(
        ["pr-page-github-info", session],
        overview("MERGED", Date.now() - 5_000),
      );
      renderChat({ sideChat });
      const link = await screen.findByRole("link", { name: `the fix, Merged: ${FOUND.title}` });
      expect(link).toHaveAttribute("data-pull-request-state", "merged");
      await user.tab();
      const card = await screen.findByTestId("pull-request-reference-card");
      expect(within(card).getByLabelText("Pull request status: Merged")).toBeInTheDocument();
      await settle();
      expect(host.lookups).toHaveLength(0);
      expect(queryClient.isFetching()).toBe(0);
      expect(overviewReads.count).toBe(0);
    },
  );

  it("keeps a newer answer over an overview read sent before it, however late it arrives", async () => {
    // A lookup sent 2 s ago said MERGED; an overview sent 3 s ago, saying OPEN, arrives after it.
    const now = Date.now();
    queryClient.setQueryData(referenceQueryKey(PR_URL, "conv_1"), {
      kind: "found",
      pr: { ...FOUND, state: "MERGED" },
      readAt: now - 2_000,
    });
    renderChat();
    expect(await screen.findByRole("link", { name: /the fix, Merged/ })).toBeInTheDocument();
    act(() => {
      queryClient.setQueryData(["pr-page-github-info", "conv_1"], overview("OPEN", now - 3_000));
    });
    await settle();
    expect(queryClient.getQueryData(referenceQueryKey(PR_URL, "conv_1"))).toMatchObject({
      pr: { state: "MERGED" },
      readAt: now - 2_000,
    });
    // The cache tells the link in a later tick; once it has, the link still says Merged.
    await settle();
    expect(screen.getByRole("link", { name: /the fix, Merged/ })).toBeInTheDocument();
    // One sent later replaces it.
    act(() => {
      queryClient.setQueryData(["pr-page-github-info", "conv_1"], overview("CLOSED", now - 1_000));
    });
    expect(await screen.findByRole("link", { name: /the fix, Closed/ })).toBeInTheDocument();
  });

  it("keeps a newer lookup over the stored list, even with the server's clock ahead", async () => {
    // A lookup said MERGED; the stored list still says OPEN, checked "later" by a clock a minute fast.
    queryClient.setQueryData(referenceQueryKey(PR_URL, "conv_1"), {
      kind: "found",
      pr: { ...FOUND, state: "MERGED" },
      readAt: Date.now() - 1_000,
    });
    renderChat();
    expect(await screen.findByRole("link", { name: /the fix, Merged/ })).toBeInTheDocument();
    act(() => {
      queryClient.setQueryData(sessionPullRequestsKey("conv_1"), stored("OPEN", -60_000));
    });
    await settle();
    await settle();
    expect(screen.getByRole("link", { name: /the fix, Merged/ })).toBeInTheDocument();
  });

  it("looks up a PR only the stored list knows, since its check time is on the server's clock", async () => {
    queryClient.setQueryData(sessionPullRequestsKey("conv_1"), stored("OPEN"));
    renderChat();
    await answer({ ...FOUND, state: "MERGED" });
    expect(host.lookups.map(({ url }) => url)).toEqual([PR_URL]);
    expect(await screen.findByRole("link", { name: /the fix, Merged/ })).toBeInTheDocument();
  });

  it("shows a PR it already read only once the reply around it finishes", async () => {
    const user = userEvent.setup();
    queryClient.setQueryData(referenceQueryKey(PR_URL, "conv_1"), {
      kind: "found",
      pr: FOUND,
      readAt: Date.now(),
    });
    const { rerender } = renderChat({ streaming: true });
    const link = screen.getByRole("link", { name: "the fix" });
    expect(link).not.toHaveAttribute("data-pull-request-state");
    await user.tab();
    // Well past the card's opening delay, still streaming: no card opens.
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 600);
        }),
    );
    expect(screen.queryByTestId("pull-request-reference-card")).toBeNull();

    rerender(chatElement());
    expect(link).toHaveAttribute("data-pull-request-state", "open");
    await user.tab({ shift: true });
    await user.tab();
    expect(await screen.findByTestId("pull-request-reference-card")).toBeInTheDocument();
    expect(host.lookups).toHaveLength(0);
  });

  it("keeps the chat's PR menu on the link, before and after its status arrives", async () => {
    renderChat();
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: /the fix/ }))).toBe(false);
    expect(await screen.findByTestId("chat-pull-request-link-menu")).toBeVisible();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    await answer(FOUND);
    const link = await screen.findByRole("link", { name: /the fix, Open/ });
    expect(fireEvent.contextMenu(link)).toBe(false);
    expect(await screen.findByTestId("chat-pull-request-link-menu")).toBeVisible();
  });

  it("reads a side chat's PR links through the side chat's own session", async () => {
    renderChat({ sideChat: "conv_side" });
    await answer(FOUND);
    expect(host.lookups.map(({ session }) => session)).toEqual(["conv_side"]);
  });

  it("gives each session its own lookup cap, so a full one doesn't hold back the next", async () => {
    const pullUrl = (number: number) => `https://github.com/acme/app/pull/${number}`;
    const links = (numbers: number[]) =>
      numbers.map((number) => `[PR ${number}](${pullUrl(number)})`).join(" and ");
    const firstSession = Array.from({ length: 61 }, (_, index) => index + 1);
    const tree = (sessionId: string, message: string) => (
      <QueryClientProvider client={queryClient}>
        <FileViewerContext.Provider value={viewer}>
          <ChatPullRequestReferenceScope sessionId={sessionId}>
            {/* Each session's messages are its own, as the chat keys them. */}
            <FilePathAwareMessageResponse key={sessionId}>{message}</FilePathAwareMessageResponse>
          </ChatPullRequestReferenceScope>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const view = render(tree("conv_1", links(firstSession)));
    // A few are read at a time, so each batch is answered as it arrives, until none are left.
    for (let answered = 0; answered < 60;) {
      // oxlint-disable-next-line no-await-in-loop -- each batch comes once the last is answered
      await waitFor(() => expect(host.lookups.length).toBeGreaterThan(answered));
      const batch = host.lookups.slice(answered);
      answered = host.lookups.length;
      // oxlint-disable-next-line no-await-in-loop -- each batch comes once the last is answered
      await act(async () => {
        for (const lookup of batch) lookup.answer(null);
      });
    }
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
    });
    // The 61st link is over conv_1's cap of 60.
    expect(host.lookups).toHaveLength(60);
    expect(host.lookups.map(({ url }) => url)).not.toContain(pullUrl(61));

    // Another session's chat starts with a cap of its own, and reads its link through its host.
    view.rerender(tree("conv_2", links([61])));
    await waitFor(() =>
      expect(host.lookups.at(-1)).toMatchObject({ session: "conv_2", url: pullUrl(61) }),
    );
  });

  it("keeps the chat it wraps mounted when the view moves to another session", async () => {
    const mounts = vi.fn();
    function Transcript() {
      useEffect(() => mounts(), []);
      return <FilePathAwareMessageResponse>{MESSAGE}</FilePathAwareMessageResponse>;
    }
    const tree = (sessionId: string) => (
      <QueryClientProvider client={queryClient}>
        <FileViewerContext.Provider value={viewer}>
          <ChatPullRequestReferenceScope sessionId={sessionId}>
            <Transcript />
          </ChatPullRequestReferenceScope>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const view = render(tree("conv_1"));
    await waitFor(() => expect(host.lookups).toHaveLength(1));
    view.rerender(tree("conv_2"));
    // The new session's view reads its links through its own host, in the same mounted chat.
    await waitFor(() => expect(host.lookups.map(({ session }) => session)).toContain("conv_2"));
    expect(mounts).toHaveBeenCalledTimes(1);

    // The new session's answer comes first; the old session's, arriving later, changes nothing.
    const [old, current] = host.lookups;
    await act(async () => current!.answer({ ...FOUND, title: "The new session's read" }));
    await act(async () =>
      old!.answer({ ...FOUND, state: "CLOSED", title: "The old session's read" }),
    );
    const link = await screen.findByRole("link", { name: /the fix, Open: The new session's read/ });
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(link).toHaveAccessibleName("the fix, Open: The new session's read");
    expect(host.lookups).toHaveLength(2);
  });

  it("follows the query cache only with Pull Requests v2, and keeps the chat mounted as it arrives", () => {
    host.pullRequestsV2 = false;
    const subscribe = vi.spyOn(queryClient.getQueryCache(), "subscribe");
    const mounts = vi.fn();
    function Transcript() {
      useEffect(() => mounts(), []);
      return null;
    }
    const tree = () => (
      <QueryClientProvider client={queryClient}>
        <ChatPullRequestReferenceScope sessionId="conv_1">
          <Transcript />
        </ChatPullRequestReferenceScope>
      </QueryClientProvider>
    );
    const view = render(tree());
    expect(subscribe).not.toHaveBeenCalled();
    // The server's flags can arrive after the chat first renders.
    host.pullRequestsV2 = true;
    view.rerender(tree());
    expect(subscribe).toHaveBeenCalledTimes(1);
    expect(mounts).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["without Pull Requests v2", { pullRequestsV2: false }, {}],
    ["outside a chat's reference scope", {}, { scoped: false }],
    ["where the session's host can't look PRs up", { serves: false }, {}],
  ])("keeps a plain link and looks nothing up %s", async (_case, hostState, options) => {
    Object.assign(host, hostState);
    renderChat(options);
    const link = screen.getByRole("link", { name: /the fix/ });
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(host.lookups).toEqual([]);
    expect(link).not.toHaveAttribute("data-pull-request-state");
    expect(link).toHaveAttribute("data-streamdown", "link");
    // Nothing to show, so no card either, not even one with only an action.
    await userEvent.setup().tab();
    expect(link).toHaveFocus();
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 500);
      });
    });
    expect(screen.queryByTestId("pull-request-reference-card")).toBeNull();
  });

  it("asks nothing of a link that isn't a PR's", () => {
    render(
      <QueryClientProvider client={queryClient}>
        <FileViewerContext.Provider value={viewer}>
          <ChatPullRequestReferenceScope sessionId="conv_1">
            <FilePathAwareMessageResponse>
              {"See [the docs](https://example.com/docs)."}
            </FilePathAwareMessageResponse>
          </ChatPullRequestReferenceScope>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByRole("link", { name: "the docs" })).toBeInTheDocument();
    expect(host.behaviorReads).toBe(0);
    expect(host.lookups).toEqual([]);
  });

  it("reads nothing for a PR address written as code, on mount, focus or hover", async () => {
    const user = userEvent.setup();
    renderChat({ text: `See \`${PR_URL}\`.` });
    const link = screen.getByRole("link", { name: PR_URL });
    expect(link).toHaveAttribute("href", PR_URL);
    expect(within(link).getByText(PR_URL).tagName).toBe("CODE");

    await user.tab();
    expect(link).toHaveFocus();
    await user.hover(link);
    await settle();
    expect(screen.queryByTestId("pull-request-reference-card")).toBeNull();
    expect(link).not.toHaveAttribute("data-pull-request-state");
    expect(host.lookups).toEqual([]);
    expect(overviewReads.count).toBe(0);
    expect(queryClient.isFetching()).toBe(0);
  });
});

describe("a plain click on a chat PR link", () => {
  let showPullRequests: ReturnType<typeof vi.fn>;
  /** The chat's viewer, whose sidebar shows each PR in its own tab unless `tabs` is false. */
  const tabsViewer = (tabs = true) => ({ ...viewer, showPullRequests, showsPullRequestTabs: tabs });
  const click = (link: HTMLElement, init: MouseEventInit = {}) => {
    const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
    act(() => {
      link.dispatchEvent(event);
    });
    return event;
  };
  const shownInSidebar = () =>
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: PR_URL },
      { classic: "stay" },
    );

  beforeEach(() => {
    showPullRequests = vi.fn();
    window.localStorage.removeItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY);
    // Where a click falls back to outside a desktop shell.
    vi.spyOn(window, "open").mockReturnValue(null);
  });
  afterEach(() => {
    window.localStorage.removeItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY);
    vi.restoreAllMocks();
  });

  it("opens it in the chat's sidebar on Automatic, before and after its status arrives", async () => {
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    const link = screen.getByRole("link", { name: /the fix/ });
    expect(link).toHaveAttribute("title", `Opens in the workspace sidebar · ${PR_URL}`);
    expect(click(link).defaultPrevented).toBe(true);
    shownInSidebar();
    await answer(FOUND);
    const withStatus = click(await screen.findByRole("link", { name: /the fix, Open/ }));
    expect(withStatus.defaultPrevented).toBe(true);
    expect(showPullRequests).toHaveBeenCalledTimes(2);
    expect(window.open).not.toHaveBeenCalled();
  });

  it.each([
    ["with its status", true],
    ["while its status is unknown", false],
  ])("says where a click opens it %s, in its title and description", async (_case, scoped) => {
    renderChat({ scoped, chatText: true, chatViewer: tabsViewer() });
    if (scoped) await answer(FOUND);
    const link = await screen.findByRole("link", {
      name: scoped ? /the fix, Open/ : "the fix",
    });
    expect(link).toHaveAttribute("title", `Opens in the workspace sidebar · ${PR_URL}`);
    expect(link).toHaveAccessibleDescription("Opens in the workspace sidebar");
  });

  it("describes nothing extra when a click opens the link itself", async () => {
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "github");
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    await answer(FOUND);
    const link = await screen.findByRole("link", { name: /the fix, Open/ });
    expect(link).toHaveAttribute("title", PR_URL);
    expect(link).not.toHaveAttribute("aria-describedby");
  });

  it("offers GitHub in the card when a click opens the sidebar, and the sidebar when it doesn't", async () => {
    const user = userEvent.setup();
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    await answer(FOUND);
    await user.tab();
    const card = await screen.findByTestId("pull-request-reference-card");
    expect(within(card).getByTestId("pull-request-reference-open-on-provider")).toHaveTextContent(
      "Open on GitHub",
    );
    cleanup();
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "github");
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    await user.tab();
    const githubCard = await screen.findByTestId("pull-request-reference-card");
    await user.click(within(githubCard).getByTestId("pull-request-reference-open-in-sidebar"));
    shownInSidebar();
  });

  it.each([
    ["the main chat", undefined],
    ["a side chat", "side_1"],
  ])(
    "keeps a link in %s inert while its reply streams, then the same focused link gets it all",
    async (_name, sideChat) => {
      const chatViewer = tabsViewer();
      const { rerender } = renderChat({ chatText: true, chatViewer, sideChat, streaming: true });
      const link = screen.getByRole("link", { name: "the fix" });
      act(() => link.focus());
      expect(link).not.toHaveAttribute("aria-describedby");
      // A click opens GitHub, as a link the chat doesn't handle does.
      click(link);
      expect(window.open).toHaveBeenCalled();
      expect(showPullRequests).not.toHaveBeenCalled();
      fireEvent.contextMenu(link);
      expect(screen.queryByTestId("chat-pull-request-link-menu")).toBeNull();
      // ⌘K offers no actions for it either.
      expect(focusedPullRequestLinkStore.getState().target).toBeNull();
      // Nothing reads a PR whose URL may still be streaming in, though the link is near the
      // viewport: no reference query is even enabled.
      await act(async () => {});
      expect(host.lookups).toHaveLength(0);
      expect(queryClient.isFetching()).toBe(0);

      rerender(chatElement({ chatText: true, chatViewer, sideChat }));
      // The same element, still focused, now with the chat's PR behavior.
      expect(screen.getByRole("link", { name: /the fix/ })).toBe(link);
      expect(link).toHaveFocus();
      // ⌘K acts on it now, with no new focus event.
      expect(focusedPullRequestLinkStore.getState().target).toMatchObject({ url: PR_URL });
      expect(link).toHaveAccessibleDescription("Opens in the workspace sidebar");
      click(link);
      shownInSidebar();
      await answer(FOUND);
      expect(await screen.findByRole("link", { name: /the fix, Open/ })).toBe(link);
      expect(await screen.findByTestId("pull-request-reference-card")).toBeInTheDocument();
      fireEvent.contextMenu(link);
      expect(await screen.findByTestId("chat-pull-request-link-menu")).toBeInTheDocument();
    },
  );

  it("opens it in the sidebar from a chat that reads no PR status", () => {
    renderChat({ scoped: false, chatText: true, chatViewer: tabsViewer() });
    const link = screen.getByRole("link", { name: "the fix" });
    expect(link).toHaveAttribute("title", `Opens in the workspace sidebar · ${PR_URL}`);
    expect(click(link).defaultPrevented).toBe(true);
    shownInSidebar();
  });

  it("opens it in the sidebar from tool output and plans too", () => {
    renderChat({ chatText: false, chatViewer: tabsViewer() });
    click(screen.getByRole("link", { name: /the fix/ }));
    shownInSidebar();
  });

  it("shows a side chat's PR in the sidebar of the chat on screen", () => {
    renderChat({ sideChat: "conv_side", chatText: true, chatViewer: tabsViewer() });
    click(screen.getByRole("link", { name: /the fix/ }));
    shownInSidebar();
  });

  it.each([
    ["Shift", { shiftKey: true }],
    ["⌘", { metaKey: true }],
    ["Ctrl", { ctrlKey: true }],
    ["Alt", { altKey: true }],
    ["middle", { button: 1 }],
  ])("keeps a %s click the link's own click", (_key, init) => {
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    click(screen.getByRole("link", { name: /the fix/ }), init);
    expect(showPullRequests).not.toHaveBeenCalled();
  });

  it.each([
    ["GitHub is chosen", { stored: "github", automatic: "omnigent", tabs: true }],
    ["Automatic gives GitHub", { stored: null, automatic: "github", tabs: true }],
    ["the sidebar shows no PR tabs", { stored: "omnigent", automatic: "omnigent", tabs: false }],
  ] as const)("opens the link on its host when %s", (_case, { stored, automatic, tabs }) => {
    if (stored !== null)
      window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, stored);
    host.automatic = automatic;
    renderChat({ chatText: true, chatViewer: tabsViewer(tabs) });
    const link = screen.getByRole("link", { name: /the fix/ });
    expect(link).toHaveAttribute("title", PR_URL);
    click(link);
    expect(showPullRequests).not.toHaveBeenCalled();
    expect(window.open).toHaveBeenCalled();
  });

  it("opens it in the sidebar when Omnigent is chosen, whatever Automatic gives", () => {
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "omnigent");
    host.automatic = "github";
    renderChat({ chatText: true, chatViewer: tabsViewer() });
    click(screen.getByRole("link", { name: /the fix/ }));
    shownInSidebar();
  });
});
