import type { FileDiff } from "@pierre/diffs/react";
import type { Comment } from "@/hooks/useComments";
import { clearLocalReviewContexts, usePendingLocalReviewContexts } from "@/lib/localReviewContext";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
// Tests for PullRequestPanel — the stacked "Files changed" view. The GitHub data
// hooks and the heavy MonacoDiffViewer are mocked; IntersectionObserver (absent
// in jsdom) is stubbed to fire immediately so lazy sections mount.

import { MobilePanelDrawer } from "./MobilePanelDrawer";
import {
  act,
  render,
  renderHook,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { parsePatchFiles } from "@pierre/diffs";
import type * as DiffsModule from "@pierre/diffs";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type * as UsePullRequestsModule from "@/hooks/usePullRequests";
import type * as UseSessionPullRequestsModule from "@/hooks/useSessionPullRequests";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type {
  PullRequest,
  PullRequestAssociation,
  PullRequestAuth,
  PullRequestChangedFile,
  PullRequestComment,
  PullRequestDiffResponse,
  PullRequestInfo,
  PullRequestRepoLabels,
  PullRequestReviewCandidates,
} from "@/hooks/usePullRequests";

const state = vi.hoisted(() => ({
  info: null as {
    data?: PullRequestInfo;
    isLoading: boolean;
    error: unknown;
    isFetching: boolean;
  } | null,
  // List rows' info by PR URL; rows without an entry read `info`.
  infoByUrl: {} as Record<string, { data?: PullRequestInfo; isLoading: boolean; error: unknown }>,
  changes: null as {
    data?: {
      available: boolean;
      data: PullRequestChangedFile[];
      has_more?: boolean;
      warning?: string;
    };
    isLoading: boolean;
    error: unknown;
    isFetching: boolean;
  } | null,
  // Per-file diffs the stubbed parsePatchFiles yields (name + optional
  // rename fields and hunk sizes), so tests can exercise renamed/pure-rename rendering.
  parsedFiles: [] as {
    name: string;
    prevName?: string;
    type?: string;
    hunks?: { unifiedLineCount: number; hunkContent: unknown[] }[];
  }[],
  // The whole-PR diff response; the panel parses its patch into per-file diffs.
  diff: null as PullRequestDiffResponse | null,
  diffError: null as Error | null,
  canEdit: true,
  // The server's word on whether the viewer owns the session; null when it doesn't say.
  sessionOwner: null as boolean | null,
  updateSessionPr: vi.fn(),
  realPrHooks: false,
  repoLabels: {
    data: undefined as PullRequestRepoLabels | undefined,
    isPending: true,
    isError: false,
    error: null as Error | null,
  },
  updateLabels: { mutate: vi.fn(), isError: false, error: null as Error | null },
  reviewCandidates: {
    data: undefined as PullRequestReviewCandidates | undefined,
    isPending: true,
    isError: false,
    error: null as Error | null,
  },
  updateReviewers: { mutate: vi.fn(), isError: false, error: null as Error | null },
  // The server's stored PRs per session; absent sessions keep what the panel seeded.
  stored: {} as Record<string, PullRequestAssociation[]>,
  // Sessions the server hasn't imported yet; others are synced.
  unsynced: new Set<string>(),
  storedFetches: 0,
  storesPrs: true,
  unlink: { mutate: vi.fn(), isPending: false, isError: false, error: null as Error | null },
  sandboxAsleep: false,
  // False once the session's host disconnects, which leaves cached live info without an error.
  serveable: undefined as boolean | undefined,
}));

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));

vi.mock("@/hooks/usePullRequests", async (importOriginal) => {
  const original = await importOriginal<typeof UsePullRequestsModule>();
  return {
    // The panel reads every info payload through the real normalizer.
    normalizePullRequestInfo: original.normalizePullRequestInfo,
    usePullRequestCommentComposer: original.usePullRequestCommentComposer,
    usePullRequestReviewThreadComposer: original.usePullRequestReviewThreadComposer,
    pullRequestCommentTooLong: original.pullRequestCommentTooLong,
    MAX_PULL_REQUEST_COMMENT_CHARACTERS: original.MAX_PULL_REQUEST_COMMENT_CHARACTERS,
    applyPullRequestLabelChange: original.applyPullRequestLabelChange,
    pullRequestLabelsMutationKey: original.pullRequestLabelsMutationKey,
    usePullRequestRepoLabels: vi.fn(() => state.repoLabels),
    useUpdatePullRequestLabels: () => state.updateLabels,
    usePullRequestMergeOptions: (
      ...args: Parameters<typeof original.usePullRequestMergeOptions>
    ) =>
      state.realPrHooks
        ? original.usePullRequestMergeOptions(...args)
        : { data: undefined, isPending: true, isError: false },
    useMergePullRequest: (id: string) =>
      state.realPrHooks
        ? original.useMergePullRequest(id)
        : { mutate: vi.fn(), isPending: false, isError: false },
    useDisablePullRequestAutoMerge: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    applyPullRequestReviewerChange: original.applyPullRequestReviewerChange,
    pullRequestReviewerKey: original.pullRequestReviewerKey,
    pullRequestReviewersMutationKey: original.pullRequestReviewersMutationKey,
    usePullRequestReviewCandidates: vi.fn(() => state.reviewCandidates),
    useUpdatePullRequestReviewers: () => state.updateReviewers,
    useUpdatePullRequestDetails: () => ({
      mutate: vi.fn(),
      reset: vi.fn(),
      isPending: false,
      isError: false,
    }),
    uploadPullRequestAttachment: vi.fn(),
    usePullRequestReadPriority: vi.fn(),
    usePullRequestInfo: vi.fn((...args: Parameters<typeof original.usePullRequestInfo>) =>
      state.realPrHooks ? original.usePullRequestInfo(...args) : state.info,
    ),
    usePullRequestInfos: vi.fn((...args: Parameters<typeof original.usePullRequestInfos>) =>
      state.realPrHooks
        ? original.usePullRequestInfos(...args)
        : args[1].map((prUrl) => state.infoByUrl[prUrl] ?? state.info),
    ),
    usePullRequestChangedFiles: vi.fn(() => state.changes),
    usePullRequestDiff: () => ({
      data: state.diff,
      isLoading: false,
      error: state.diffError,
      isFetching: false,
    }),
    usePullRequestCommits: () => ({ data: undefined, isLoading: false, error: null }),
    usePullRequestCommitDiff: () => ({ data: undefined, isLoading: false, error: null }),
    usePullRequestCommitsUnsupported: () => false,
    fetchPullRequestFileContents: async () => ({ before: "old", after: "new" }),
    // The account selector (shown in the repo-unresolved empty state) calls this;
    // stub the mutation shape it reads.
    useUpdateSessionPr: (id: string) =>
      state.realPrHooks
        ? original.useUpdateSessionPr(id)
        : { mutate: state.updateSessionPr, isPending: false, isError: false },
    useSetPullRequestPreference: () => ({
      mutate: () => {},
      isPending: false,
      isError: false,
      error: null,
    }),
  };
});
vi.mock("@/hooks/useSessionPullRequests", async (importOriginal) => {
  const original = await importOriginal<typeof UseSessionPullRequestsModule>();
  const { useQuery } = await import("@tanstack/react-query");
  return {
    sessionPullRequestsKey: original.sessionPullRequestsKey,
    storedListToShow: original.storedListToShow,
    storesSessionPullRequests: () => state.storesPrs,
    useSessionPullRequests: (id: string | undefined) => {
      return useQuery({
        queryKey: original.sessionPullRequestsKey(id),
        queryFn: async () => {
          state.storedFetches += 1;
          return { prs: state.stored[id ?? ""] ?? [], synced: !state.unsynced.has(id ?? "") };
        },
        // Sessions without a server list here read live info only.
        enabled: !!id && id in state.stored && state.storesPrs,
      });
    },
    useUnlinkSessionPr: () => state.unlink,
  };
});
vi.mock("@/hooks/usePermissions", () => ({
  useCanEdit: () => state.canEdit,
  useIsSessionOwner: () => state.sessionOwner,
}));
let sandboxStarting = false;
vi.mock("@/hooks/useSessionReconnect", () => ({ useSandboxStarting: () => sandboxStarting }));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceAsleep: () => state.sandboxAsleep,
  useWorkspaceServeable: () => state.serveable,
}));

// The diff rendering (@pierre/diffs) is exercised by the library itself; here
// we only assert a section renders one diff per parsed file. parsePatchFiles is
// stubbed to yield the files configured on `state` (name + optional rename
// metadata), matching the whole-PR patch.
vi.mock("@pierre/diffs", () => ({
  parsePatchFiles: vi.fn(() => [
    { files: state.parsedFiles.map((parsed) => ({ hunks: [], ...parsed })) },
  ]),
}));
vi.mock("@pierre/diffs/react", () => ({
  FileDiff: ({
    fileDiff,
    renderGutterUtility,
    lineAnnotations,
    renderAnnotation,
  }: React.ComponentProps<typeof FileDiff>) => (
    <div data-testid="diff" data-path={fileDiff.name}>
      {renderGutterUtility?.(() => ({ lineNumber: 1, side: "additions" }))}
      {lineAnnotations?.map((annotation) => (
        <div key={`${annotation.side}:${annotation.lineNumber}`}>
          {renderAnnotation?.(annotation)}
        </div>
      ))}
    </div>
  ),
}));
// The resolved theme mode drives @pierre/diffs' themeType.
vi.mock("@/components/theme/useResolvedThemeMode", () => ({
  useResolvedThemeMode: () => "light",
}));
// The Summary tab renders markdown via MessageResponse (Streamdown); stub it to
// a passthrough so tests assert the text without the real renderer.
vi.mock("@/components/ai-elements/message", () => ({
  MessageResponse: ({ children }: { children: string }) => (
    <div data-testid="markdown">{children}</div>
  ),
}));

import {
  usePullRequestInfo,
  usePullRequestInfos,
  usePullRequestChangedFiles,
  usePullRequestReadPriority,
  usePullRequestRepoLabels,
  usePullRequestReviewCandidates,
} from "@/hooks/usePullRequests";

import { selectPullRequestInPanel } from "./selectPullRequestInPanel";
import {
  PullRequestPanel,
  derivePullRequestPanelState,
  LARGE_DIFF_THRESHOLD,
  type PullRequestSubtab,
} from "./PullRequestPanel";
import { RunnerOfflineError } from "@/hooks/useWorkspaceChangedFiles";
import { viewedStorageKey } from "@/lib/pullRequestViewed";

const FORGE_DISPLAY = {
  id: "example_forge",
  display_name: "Example Forge",
  request_name: "pull request",
  number_prefix: "!",
};

const OTHER_PR: PullRequestAssociation = {
  url: "https://github.com/acme/app/pull/6001",
  host: "github.com",
  repository: "acme/app",
  number: 6001,
  relationship: "attached",
};

/** A parsed hunk stub that renders `unifiedLineCount` lines. */
function hunk(unifiedLineCount: number) {
  return { unifiedLineCount, hunkContent: [] };
}

function file(
  path: string,
  status: PullRequestChangedFile["status"],
  adds: number | null = 1,
  dels: number | null = 0,
): PullRequestChangedFile {
  return {
    path,
    name: path.split("/").pop() ?? path,
    status,
    bytes: null,
    modified_at: null,
    lines_added: adds,
    lines_removed: dels,
  };
}

function renderPanel(
  mobile = false,
  active?: boolean,
  onOpenPullRequest?: (url: string, section?: PullRequestSubtab) => void,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    client,
    ...render(
      <PullRequestPanel
        conversationId="conv_1"
        active={active}
        onOpenPullRequest={onOpenPullRequest}
      />,
      {
        wrapper: ({ children }) => (
          <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, comment_anchor_metadata: true }}>
            <QueryClientProvider client={client}>
              {mobile ? (
                <MobilePanelDrawer open title="Pull Requests" onClose={() => {}}>
                  {children}
                </MobilePanelDrawer>
              ) : (
                children
              )}
            </QueryClientProvider>
          </CapabilitiesProvider>
        ),
      },
    ),
  };
}

/** Render, then switch to the Changes tab — Summary is the default, so the
 *  diff view (and its toolbar) only exists after activating Changes. Radix
 *  tabs select on pointer-down, so mouseDown (not click) flips the tab. */
function renderChanges() {
  const r = renderPanel();
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
  return r;
}

/**
 * Sidebar rows and section toggles by name. A file's copy and overflow buttons carry the
 * path in their labels and the overflow trigger reports aria-expanded, so skip labeled buttons.
 */
function fileRowButtons(name: RegExp) {
  return screen
    .getAllByRole("button", { name })
    .filter((button) => !button.hasAttribute("aria-label"));
}

/** Render, then switch to the Comments tab (see renderChanges). */
function renderComments() {
  const r = renderPanel();
  fireEvent.mouseDown(screen.getByRole("tab", { name: /^Comments/ }));
  return r;
}

/** Silences console.error for the current test and returns a reader for the React
 *  duplicate- and missing-key warnings logged so far. */
function watchKeyWarnings(): () => string[] {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {});
  onTestFinished(() => errors.mockRestore());
  return () =>
    errors.mock.calls
      .map(([message]) => String(message))
      .filter((message) => /same key|unique "key"/.test(message));
}

/** The markdown body of each comment card, in rendered order. Only the active
 *  tab mounts, so on the Comments tab every markdown block is a comment. */
function commentBodies(): (string | null)[] {
  return screen.getAllByTestId("markdown").map((el) => el.textContent);
}

let scrollIntoView: ReturnType<typeof vi.fn>;

beforeEach(() => {
  // The diff-layout toggle seeds from persisted prefs; start each test clean.
  window.localStorage.clear();
  state.realPrHooks = false;
  state.infoByUrl = {};
  state.stored = {};
  state.unsynced = new Set();
  state.storedFetches = 0;
  state.storesPrs = true;
  state.unlink = { mutate: vi.fn(), isPending: false, isError: false, error: null };
  state.sandboxAsleep = false;
  state.serveable = undefined;
  // Fire the observer callback immediately on observe so lazy sections mount.
  class IO {
    private cb: IntersectionObserverCallback;
    constructor(cb: IntersectionObserverCallback) {
      this.cb = cb;
    }
    observe(el: Element) {
      this.cb(
        [{ isIntersecting: true, target: el } as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      );
    }
    unobserve() {}
    disconnect() {}
    takeRecords(): IntersectionObserverEntry[] {
      return [];
    }
  }
  vi.stubGlobal("IntersectionObserver", IO);
  scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];

  state.info = {
    data: {
      object: "session.github.info",
      available: true,
      gh_available: true,
      authenticated: true,
      branch: "test/pr-view",
      base_ref: "main",
      repo: { name_with_owner: "acme/app" },
      pr: {
        number: 6000,
        title: "chore: dummy PR",
        state: "OPEN",
        url: "https://example.com/pr/6000",
        is_draft: false,
        author: "dev",
        base_ref: "main",
        head_ref: "test/pr-view",
        checks: {
          passing: 66,
          failing: 2,
          pending: 0,
          total: 68,
          runs: [
            { name: "unit tests", bucket: "passing", url: null },
            { name: "e2e", bucket: "failing", url: null },
          ],
        },
      },
    },
    isLoading: false,
    error: null,
    isFetching: false,
  };
  state.changes = {
    data: {
      available: true,
      data: [file("hello.py", "created"), file("src/app.ts", "modified", 3, 1)],
    },
    isLoading: false,
    error: null,
    isFetching: false,
  };
  // Default parsed diffs mirror the two changed files above.
  state.parsedFiles = [{ name: "hello.py" }, { name: "src/app.ts" }];
  state.diff = { object: "session.github.pr_diff", patch: "PATCH" };
  state.diffError = null;
  state.canEdit = true;
  state.sessionOwner = null;
  state.repoLabels = { data: undefined, isPending: true, isError: false, error: null };
  state.updateLabels = { mutate: vi.fn(), isError: false, error: null };
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("PullRequestPanel", () => {
  it.each([
    { mobile: false, multiple: false },
    { mobile: true, multiple: false },
    { mobile: false, multiple: true },
    { mobile: true, multiple: true },
  ])(
    "restores cached PR details after session switches and remounts ($mobile, $multiple)",
    async ({ mobile, multiple }) => {
      state.realPrHooks = true;
      const url = state.info!.data!.pr!.url;
      const payload = {
        ...state.info!.data!,
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          {
            url,
            host: "github.com",
            repository: "acme/app",
            number: 6000,
            relationship: "attached",
          },
        ],
      };
      if (multiple) {
        payload.prs.push({ ...payload.prs[0]!, url: `${url}1`, number: 60001 });
      }
      let refreshing = false;
      const fetchMock = vi.fn(() =>
        refreshing
          ? new Promise<Response>(() => {})
          : Promise.resolve(new Response(JSON.stringify(payload))),
      );
      vi.stubGlobal("fetch", fetchMock);
      const user = userEvent.setup();
      const { client, rerender } = renderPanel(mobile);
      if (multiple) {
        await user.click(
          await screen.findByRole("button", { name: "acme/app #6000 — chore: dummy PR" }),
        );
      }
      await waitFor(() => {
        expect(client.getQueryData(["github-info", "conv_1", url])).toBeDefined();
      });
      await user.click(await screen.findByRole("tab", { name: "Comments" }));
      expect(screen.getByRole("tab", { name: "Comments" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      // A subsequent poll replaces the original response in the shared cache.
      payload.pr = { ...payload.pr!, title: "Updated by polling" };
      await act(() => client.refetchQueries({ queryKey: ["github-info", "conv_1"] }));
      expect(await screen.findByText("Updated by polling")).toBeVisible();

      expect(client.getQueryData(["pull-request-panel-view", "conv_1"])).toMatchObject({
        subtab: "comments",
      });
      rerender(<PullRequestPanel conversationId="conv_other" />);
      if (multiple) {
        expect(await screen.findByRole("list", { name: "Pull requests" })).toBeVisible();
      } else {
        expect(await screen.findByRole("tab", { name: "Summary" })).toHaveAttribute(
          "aria-selected",
          "true",
        );
      }
      fetchMock.mockClear();
      rerender(<PullRequestPanel conversationId="conv_1" />);
      expect(screen.getByText("Updated by polling")).toBeVisible();
      expect(screen.getByRole("tab", { name: "Comments" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(fetchMock).not.toHaveBeenCalled();

      // Even a stale response remains visible while the return refresh is pending.
      rerender(<div />);
      await act(() =>
        client.invalidateQueries({ queryKey: ["github-info", "conv_1"], refetchType: "none" }),
      );
      refreshing = true;
      rerender(<PullRequestPanel conversationId="conv_1" />);
      expect(screen.getByText("Updated by polling")).toBeVisible();
      expect(screen.getByRole("tab", { name: "Comments" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.queryByText("Loading pull requests…")).toBeNull();
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    },
  );

  it.each(["UNKNOWN", "BLOCKED", "error"])(
    "keeps compact confirmation and pending refusal through a polling transition: %s",
    async (transition) => {
      state.realPrHooks = true;
      const url = "https://github.com/acme/app/pull/6000";
      const head = "a".repeat(40);
      const payload = {
        ...state.info!.data!,
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          OTHER_PR,
          {
            url,
            host: "github.com",
            repository: "acme/app",
            number: 6000,
            relationship: "attached",
          },
        ],
        capabilities: { merging: true },
        pr: { ...state.info!.data!.pr!, url, head_sha: head, merge_state_status: "CLEAN" },
      };
      let failed = false;
      let respond: (response: Response) => void = () => {};
      const requests: unknown[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const path = new URL(String(input), "http://localhost").pathname;
          if (path.endsWith("/merge-options"))
            return new Response(JSON.stringify({ methods: ["squash"], default: "squash" }));
          if (path.endsWith("/merge")) {
            requests.push(JSON.parse(String(init?.body)));
            return new Promise<Response>((resolve) => {
              respond = resolve;
            });
          }
          return new Response(
            JSON.stringify(failed ? { error: { message: "Temporary failure" } } : payload),
            { status: failed ? 502 : 200 },
          );
        }),
      );
      const user = userEvent.setup();
      const { client } = renderPanel();
      await user.click(await screen.findByRole("button", { name: "Merge" }));
      const confirm = await screen.findByRole("button", { name: "Squash and merge" });
      const dialog = screen.getByRole("dialog");
      payload.pr.merge_state_status = transition === "error" ? "CLEAN" : transition;
      payload.pr.head_sha = "b".repeat(40);
      failed = transition === "error";
      await act(() => client.refetchQueries({ queryKey: ["github-info", "conv_1"] }));
      expect(screen.getByRole("dialog")).toBe(dialog);
      if (failed) {
        await waitFor(() => expect(confirm).toBeDisabled());
        failed = false;
        await act(() => client.refetchQueries({ queryKey: ["github-info", "conv_1"] }));
      }
      await user.click(confirm);
      expect(requests).toEqual([{ pr_url: url, merge_method: "squash", expected_head: head }]);
      payload.pr.merge_state_status = "BLOCKED";
      await act(() => client.refetchQueries({ queryKey: ["github-info", "conv_1"] }));
      expect(within(dialog).getByRole("button", { name: "Merging…" })).toBeDisabled();
      await act(async () =>
        respond(
          new Response(JSON.stringify({ error: { message: "Head changed; refresh and retry" } }), {
            status: 409,
          }),
        ),
      );
      expect(await within(dialog).findByRole("alert")).toHaveTextContent("Head changed");
      expect(screen.getByRole("dialog")).toBe(dialog);
    },
  );

  it("keeps a linked PR selected in details while an older stored-list read finishes", async () => {
    state.realPrHooks = true;
    const one = "https://github.com/acme/app/pull/1";
    const two = "https://github.com/acme/app/pull/2";
    const association = (url: string, number: number): PullRequestAssociation => ({
      url,
      number,
      host: "github.com",
      repository: "acme/app",
      relationship: "attached",
      title: `PR ${number}`,
    });
    const first = association(one, 1);
    const second = association(two, 2);
    state.stored.conv_1 = [first];
    let attached = false;
    const payload = (url: string) => ({
      ...state.info!.data!,
      tracking_available: true,
      selected_pr_url: url,
      prs: attached ? [first, second] : [first],
      pr: {
        ...state.info!.data!.pr!,
        url,
        number: url === two ? 2 : 1,
        title: url === two ? "PR 2" : "PR 1",
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new URL(String(input), "http://localhost");
        if (init?.method === "POST") attached = true;
        return new Response(
          JSON.stringify(
            payload(init?.method === "POST" ? two : (request.searchParams.get("pr_url") ?? one)),
          ),
        );
      }),
    );
    const user = userEvent.setup();
    const { client } = renderPanel();
    await screen.findByRole("link", { name: /PR 1/ });
    let resolveStored: (value: {
      prs: PullRequestAssociation[];
      synced: boolean;
    }) => void = () => {};
    const oldRead = client
      .fetchQuery({
        queryKey: ["session-pull-requests", "conv_1"],
        queryFn: () =>
          new Promise<{ prs: PullRequestAssociation[]; synced: boolean }>((resolve) => {
            resolveStored = resolve;
          }),
      })
      .catch(() => {});
    await user.click(screen.getByRole("button", { name: "Link a PR" }));
    await user.type(screen.getByRole("textbox", { name: "Pull request URL" }), two);
    await user.click(screen.getByRole("button", { name: "Link" }));
    await screen.findByRole("link", { name: /PR 2/ });
    expect(client.getQueryData(["session-pull-requests", "conv_1"])).toMatchObject({
      prs: [first, second],
      synced: true,
    });
    await act(async () => {
      resolveStored({ prs: [first], synced: true });
      await oldRead;
    });
    expect(screen.getByRole("link", { name: /PR 2/ })).toBeVisible();
    await act(async () => {
      client.setQueryData(["session-pull-requests", "conv_1"], {
        prs: [first, second],
        synced: true,
      });
    });
    expect(screen.getByRole("link", { name: /PR 2/ })).toBeVisible();
  });

  it.each([1, 2])(
    "uses one mobile heading with working header actions for %i PRs",
    async (count) => {
      const user = userEvent.setup();
      state.storesPrs = false;
      const url = state.info!.data!.pr!.url;
      Object.assign(state.info!.data!, {
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          {
            url,
            host: "github.com",
            repository: "acme/app",
            number: 6000,
            relationship: "attached",
          },
          ...(count > 1 ? [OTHER_PR] : []),
        ],
      });
      const { client } = renderPanel(true);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const heading = screen.getByRole("heading", { name: "Pull Requests" });
      const header = heading.closest("header")!;
      expect(screen.getAllByRole("heading", { name: "Pull Requests" })).toHaveLength(1);
      await user.click(within(header).getByRole("button", { name: "Refresh" }));
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session-pull-requests", "conv_1"] });
      await user.click(within(header).getByRole("button", { name: "Link a PR" }));
      expect(screen.getByRole("textbox", { name: "Pull request URL" })).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Cancel" }));
      if (count > 1) {
        await user.click(screen.getByRole("button", { name: "acme/app #6000 — chore: dummy PR" }));
      }
      expect(within(header).getByRole("button", { name: "Unlink PR" })).toBeEnabled();
      expect(screen.getByRole("tab", { name: "Summary" })).toBeVisible();
      if (count > 1) {
        await user.click(within(header).getByRole("button", { name: "All pull requests (2)" }));
        expect(within(header).queryByRole("button", { name: "Unlink PR" })).toBeNull();
        expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
      } else {
        expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
        expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
      }
    },
  );

  it("shows the PR title in the header and CI check pills on the Summary tab", async () => {
    renderPanel();
    // The header names the panel, never the provider.
    const heading = screen.getByRole("heading", { name: "Pull Requests" });
    expect(heading).not.toHaveAttribute("title");
    // Title + number live in the shared header (both tabs).
    expect(await screen.findByText("chore: dummy PR")).toBeInTheDocument();
    expect(screen.getByText("#6000")).toBeInTheDocument();
    // The provider belongs to the PR, so its glyph rides in that title row.
    const providerName = screen.getByText("GitHub");
    expect(providerName).toHaveClass("sr-only");
    expect(providerName.parentElement).toHaveAttribute("title", "GitHub");
    expect(heading).not.toContainElement(providerName);
    expect(providerName.closest("div")).toContainElement(screen.getByText("#6000"));
    // CI checks render on the Summary tab (the default) as labeled pills. A
    // zero bucket (pending) renders no pill.
    expect(screen.getByText("Checks")).toBeInTheDocument();
    expect(screen.getByText(/66\s*passed/)).toBeInTheDocument();
    expect(screen.getByText(/2\s*failed/)).toBeInTheDocument();
    expect(screen.queryByText(/pending/)).toBeNull();
    expect(screen.queryByRole("button", { name: /cancelled|skipped/ })).toBeNull();
  });

  it("polls only while active and refreshes stale info on reactivation", async () => {
    const user = userEvent.setup();
    state.info!.data!.tracking_available = true;
    const url = state.info!.data!.pr!.url;
    state.stored.conv_1 = [
      { url, host: "github.com", repository: "acme/app", number: 6000, relationship: "attached" },
      {
        url: "https://github.com/acme/app/pull/6001",
        host: "github.com",
        repository: "acme/app",
        number: 6001,
        relationship: "attached",
      },
    ];
    const refetchQueries = vi.spyOn(QueryClient.prototype, "refetchQueries");
    onTestFinished(() => refetchQueries.mockRestore());
    const { rerender } = renderPanel(false, false);

    // A collapsed rail keeps the panel mounted but must not poll.
    expect(await screen.findByText("chore: dummy PR")).toBeInTheDocument();
    expect(await screen.findByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(
      vi.mocked(usePullRequestInfo).mock.calls.every(([, options]) => options?.poll === false),
    ).toBe(true);
    const rowUrls = state.stored.conv_1.map((pr) => pr.url);
    expect(usePullRequestInfos).toHaveBeenLastCalledWith("conv_1", rowUrls, { poll: false });
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", undefined);

    expect(refetchQueries).not.toHaveBeenCalled();

    rerender(<PullRequestPanel conversationId="conv_1" active />);
    expect(usePullRequestInfos).toHaveBeenLastCalledWith("conv_1", rowUrls, { poll: "list" });
    // List rows wait their turn; only an open details view reads ahead of them.
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", undefined);
    // Turning the poll back on doesn't fetch by itself.
    expect(refetchQueries).toHaveBeenCalledWith({
      queryKey: ["github-info", "conv_1"],
      stale: true,
    });
    await user.click(screen.getByRole("button", { name: "acme/app #6000 — chore: dummy PR" }));
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: url,
    });
    // Details don't poll the list rows.
    expect(usePullRequestInfos).toHaveBeenLastCalledWith("conv_1", [], { poll: "list" });
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", url);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: url,
    });
    rerender(<PullRequestPanel conversationId="conv_1" active={false} />);
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: false,
      prUrl: url,
    });
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", undefined);
    rerender(<PullRequestPanel conversationId="conv_1" active />);
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: url,
    });
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", url);
    await user.click(screen.getByRole("button", { name: "All pull requests (2)" }));
    expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(usePullRequestInfo).toHaveBeenCalledWith("conv_1", {
      poll: "list",
      prUrl: url,
    });
    expect(usePullRequestReadPriority).toHaveBeenLastCalledWith("conv_1", undefined);
    await user.click(screen.getByRole("button", { name: "acme/app #6000 — chore: dummy PR" }));
    expect(screen.getByRole("tab", { name: "Summary" })).toHaveAttribute("aria-selected", "true");
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: url,
    });
  });

  it("shows cancelled and skipped checks as separate grey pills listing their jobs", async () => {
    const user = userEvent.setup();
    state.info!.data!.pr!.checks = {
      passing: 0,
      failing: 0,
      pending: 0,
      cancelled: 1,
      skipped: 2,
      total: 3,
      runs: [
        { name: "cancelled job", bucket: "cancelled", url: null },
        { name: "skipped job", bucket: "skipped", url: null },
        { name: "another skipped job", bucket: "skipped", url: null },
      ],
    };
    renderPanel();

    for (const label of ["1 cancelled", "2 skipped"]) {
      expect(screen.getByRole("button", { name: label })).toHaveClass(
        "bg-muted",
        "text-muted-foreground",
        "rounded-full",
      );
    }
    expect(screen.queryByRole("button", { name: /passed|failed|pending/ })).toBeNull();

    await user.hover(screen.getByRole("button", { name: "2 skipped" }));
    const rows = await screen.findAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual(["skipped job", "another skipped job"]);
  });

  it("shows each assigned reviewer with its current state and team kind", () => {
    state.info!.data!.pr!.reviewers = [
      { login: "alice", kind: "user", state: "PENDING" },
      { login: "bob", kind: "user", state: "APPROVED" },
      { login: "carol", kind: "user", state: "COMMENTED" },
      { login: "platform-team", kind: "team", state: "CHANGES_REQUESTED" },
      { login: "former-reviewer", kind: "user", state: "DISMISSED" },
    ];
    renderPanel();

    expect(screen.getByRole("heading", { name: "Reviewers" })).toBeInTheDocument();
    for (const [subject, status] of [
      ["alice", "Pending"],
      ["bob", "Approved"],
      ["carol", "Commented"],
      ["Team platform-team", "Changes requested"],
      ["former-reviewer", "Dismissed"],
    ]) {
      expect(screen.getByRole("listitem", { name: `${subject}: ${status}` })).toBeInTheDocument();
    }
    expect(screen.getByText("(team)")).toBeInTheDocument();

    const reviewersSection = screen.getByRole("heading", { name: "Reviewers" }).closest("section");
    const checksSection = screen.getByRole("heading", { name: "Checks" }).closest("section");
    expect(reviewersSection).not.toBeNull();
    expect(checksSection).not.toBeNull();
    expect(
      reviewersSection!.compareDocumentPosition(checksSection!) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows an empty reviewer section when the host reports no reviewers", () => {
    state.info!.data!.pr!.reviewers = [];
    renderPanel();

    expect(screen.getByRole("heading", { name: "Reviewers" })).toBeInTheDocument();
    expect(screen.getByText("No reviewers assigned.")).toBeInTheDocument();
  });

  it("omits reviewers for a host that does not include the optional field", () => {
    renderPanel();

    expect(screen.queryByRole("heading", { name: "Reviewers" })).toBeNull();
  });

  it("updates reviewers when the active PR changes", () => {
    state.info!.data!.pr!.reviewers = [{ login: "alice", kind: "user", state: "PENDING" }];
    const { rerender } = renderPanel();
    expect(screen.getByRole("listitem", { name: "alice: Pending" })).toBeInTheDocument();

    state.info!.data!.pr = {
      ...state.info!.data!.pr!,
      number: 6001,
      title: "chore: another PR",
      reviewers: [{ login: "platform-team", kind: "team", state: "APPROVED" }],
    };
    rerender(<PullRequestPanel conversationId="conv_1" />);

    expect(screen.queryByRole("listitem", { name: "alice: Pending" })).toBeNull();
    expect(
      screen.getByRole("listitem", { name: "Team platform-team: Approved" }),
    ).toBeInTheDocument();
  });

  describe("title and description editing", () => {
    const prUrl = "https://github.com/acme/app/pull/6000";

    beforeEach(() => {
      state.info!.data!.selected_pr_url = prUrl;
      state.info!.data!.capabilities = {
        account_switching: true,
        base_remote_selection: true,
        line_counts: true,
        linked_pr_diff: true,
        details_editing: true,
        attachment_uploads: true,
      };
    });

    it("opens the title and description editors on the selected PR", () => {
      renderPanel();

      fireEvent.click(screen.getByRole("button", { name: "Edit title" }));
      expect(screen.getByRole("textbox", { name: "Pull request title" })).toHaveValue(
        state.info!.data!.pr!.title,
      );
      fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
      expect(screen.getByRole("textbox", { name: "Pull request description" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Attach images or videos" })).toBeInTheDocument();
    });

    it.each([
      [
        "a view-only collaborator",
        () => {
          state.canEdit = false;
        },
      ],
      [
        "a host without details editing",
        () => {
          delete state.info!.data!.capabilities;
        },
      ],
      [
        "a host that names no selected PR",
        () => {
          delete state.info!.data!.selected_pr_url;
        },
      ],
    ])("offers no title or description editing to %s", (_caller, setup) => {
      setup();
      renderPanel();

      expect(screen.queryByRole("button", { name: "Edit title" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit description" })).not.toBeInTheDocument();
    });
  });

  describe("reviewer editing", () => {
    const prUrl = "https://github.com/acme/app/pull/6000";

    beforeEach(() => {
      state.info!.data!.selected_pr_url = prUrl;
      state.info!.data!.pr!.reviewers = [
        { login: "alice", kind: "user", state: "PENDING" },
        { login: "bob", kind: "user", state: "APPROVED" },
      ];
      state.info!.data!.capabilities = {
        account_switching: true,
        base_remote_selection: true,
        line_counts: true,
        linked_pr_diff: true,
        reviewer_editing: true,
      };
    });

    it("wires the rows and the picker to the selected PR", () => {
      renderPanel();

      fireEvent.click(screen.getByRole("button", { name: "Withdraw review request from alice" }));
      expect(state.updateReviewers.mutate).toHaveBeenLastCalledWith({
        prUrl,
        add: [],
        remove: [{ login: "alice", kind: "user", state: "PENDING" }],
      });
      fireEvent.click(screen.getByRole("button", { name: "Re-request review from bob" }));
      expect(state.updateReviewers.mutate).toHaveBeenLastCalledWith({
        prUrl,
        add: [{ login: "bob", kind: "user", state: "APPROVED" }],
        remove: [],
      });
      expect(usePullRequestReviewCandidates).toHaveBeenLastCalledWith("conv_1", prUrl, false);
      fireEvent.click(screen.getByRole("button", { name: "Request reviewers" }));
      expect(usePullRequestReviewCandidates).toHaveBeenLastCalledWith("conv_1", prUrl, true);
    });

    it.each([
      [
        "a view-only collaborator",
        () => {
          state.canEdit = false;
        },
      ],
      [
        "a host without reviewer editing",
        () => {
          delete state.info!.data!.capabilities;
        },
      ],
      [
        "a host that names no selected PR",
        () => {
          delete state.info!.data!.selected_pr_url;
        },
      ],
    ])("shows reviewers read-only for %s", (_caller, setup) => {
      setup();
      renderPanel();

      expect(screen.getByRole("listitem", { name: "alice: Pending" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Request reviewers" })).toBeNull();
      expect(screen.queryByRole("button", { name: /review request from|review from/ })).toBeNull();
    });
  });

  describe("labels", () => {
    const prUrl = "https://github.com/acme/app/pull/6000";
    const bug = { name: "bug", color: "d73a4a", description: "Something isn't working" };
    const docs = { name: "Docs", color: "0075ca", description: null };

    beforeEach(() => {
      state.info!.data!.selected_pr_url = prUrl;
      state.info!.data!.pr!.labels = [docs, bug];
      state.info!.data!.capabilities = {
        account_switching: true,
        base_remote_selection: true,
        line_counts: true,
        linked_pr_diff: true,
        label_editing: true,
      };
    });

    it("lists the PR's labels by name between reviewers and checks", () => {
      state.info!.data!.pr!.reviewers = [];
      renderPanel();

      const list = screen.getByRole("list", { name: "Labels" });
      expect(
        within(list)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(["bug", "Docs"]);
      expect(within(list).getAllByRole("listitem")[0]).toHaveAttribute(
        "title",
        "Something isn't working",
      );
      const labels = list.closest("section")!;
      const reviewers = screen.getByRole("heading", { name: "Reviewers" }).closest("section")!;
      const checks = screen.getByText("Checks").closest("section")!;
      expect(
        reviewers.compareDocumentPosition(labels) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        labels.compareDocumentPosition(checks) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      // Reviewers and labels share one row, the labels column bordering the reviewers,
      // above a divider.
      const row = reviewers.parentElement!.parentElement!;
      expect(row).toContainElement(labels);
      expect(labels.parentElement).toHaveClass("border-l");
      expect(row.nextElementSibling).toHaveAttribute("data-slot", "separator");
    });

    it("wires editing to the selected PR: chips remove, and the picker loads on open", () => {
      renderPanel();

      fireEvent.click(screen.getByRole("button", { name: "Remove label bug" }));
      expect(state.updateLabels.mutate).toHaveBeenLastCalledWith({
        prUrl,
        add: [],
        remove: [bug],
      });
      expect(usePullRequestRepoLabels).toHaveBeenLastCalledWith("conv_1", prUrl, false);
      fireEvent.click(screen.getByRole("button", { name: "Edit labels" }));
      expect(usePullRequestRepoLabels).toHaveBeenLastCalledWith("conv_1", prUrl, true);
      expect(screen.getByRole("combobox", { name: "Filter labels" })).toBeInTheDocument();
    });

    it.each([
      [
        "a view-only collaborator",
        () => {
          state.canEdit = false;
        },
      ],
      [
        "a host without label editing",
        () => {
          delete state.info!.data!.capabilities;
        },
      ],
    ])("shows labels read-only for %s", (_caller, setup) => {
      setup();
      renderPanel();

      expect(screen.getByRole("list", { name: "Labels" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit labels" })).toBeNull();
      expect(screen.queryByRole("button", { name: /^Remove label/ })).toBeNull();
    });

    it.each([
      [
        "does not report labels",
        () => {
          delete state.info!.data!.pr!.labels;
        },
      ],
      [
        "names no selected PR",
        () => {
          delete state.info!.data!.selected_pr_url;
        },
      ],
    ])("omits labels when the host %s", (_case, setup) => {
      setup();
      renderPanel();

      expect(screen.queryByRole("heading", { name: "Labels" })).toBeNull();
    });
  });

  describe("projects and milestone", () => {
    beforeEach(() => {
      state.info!.data!.selected_pr_url = "https://github.com/acme/app/pull/6000";
      state.info!.data!.pr!.labels = [];
    });

    it("lists projects and the milestone below labels, beside reviewers", () => {
      state.info!.data!.pr!.reviewers = [];
      state.info!.data!.pr!.projects = [
        { title: "Roadmap", status: "In progress" },
        { title: "Triage", status: null },
      ];
      state.info!.data!.pr!.milestone = {
        title: "v1.2",
        due_on: "2026-12-31T00:00:00Z",
        url: "https://github.com/acme/app/milestone/3",
      };
      renderPanel();

      const projects = screen.getByRole("list", { name: "Projects" });
      expect(
        within(projects)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(["Roadmap· In progress", "Triage"]);
      const milestone = screen.getByRole("link", { name: "v1.2" });
      expect(milestone).toHaveAttribute("href", "https://github.com/acme/app/milestone/3");
      expect(milestone.parentElement).toHaveTextContent(/Due .*31.*2026|Due .*2026.*31/);

      const labels = screen.getByRole("heading", { name: "Labels" }).closest("section")!;
      const projectsSection = projects.closest("section")!;
      const milestoneSection = milestone.closest("section")!;
      expect(labels.parentElement).toContainElement(projectsSection);
      expect(labels.parentElement).toContainElement(milestoneSection);
      expect(
        labels.compareDocumentPosition(projectsSection) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        projectsSection.compareDocumentPosition(milestoneSection) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      const reviewers = screen.getByRole("heading", { name: "Reviewers" }).closest("section")!;
      expect(reviewers.parentElement!.parentElement).toContainElement(labels.parentElement);
    });

    it("says when the PR has no projects or milestone", () => {
      state.info!.data!.pr!.projects = [];
      state.info!.data!.pr!.milestone = null;
      renderPanel();

      expect(screen.getByText("No projects.")).toBeInTheDocument();
      expect(screen.getByText("No milestone.")).toBeInTheDocument();
    });

    it("omits both when the host does not report them", () => {
      renderPanel();

      expect(screen.queryByRole("heading", { name: "Projects" })).toBeNull();
      expect(screen.queryByRole("heading", { name: "Milestone" })).toBeNull();
    });
  });

  describe("merge button", () => {
    beforeEach(() => {
      state.info!.data!.selected_pr_url = "https://github.com/acme/app/pull/6000";
      state.info!.data!.pr!.head_sha = "a".repeat(40);
      state.info!.data!.pr!.merge_state_status = "CLEAN";
      state.info!.data!.pr!.auto_merge = null;
      state.info!.data!.capabilities = {
        account_switching: true,
        base_remote_selection: true,
        line_counts: true,
        linked_pr_diff: true,
        merging: true,
      };
    });

    it("sits below the checks and opens the merge dialog", () => {
      renderPanel();

      const merge = screen.getByRole("region", { name: "Merge" });
      const checks = screen.getByText("Checks").closest("section")!;
      expect(checks.compareDocumentPosition(merge) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      fireEvent.click(within(merge).getByRole("button", { name: "Merge pull request" }));
      expect(screen.getByText("Merge pull request #6000?")).toBeInTheDocument();
    });

    it.each([
      [true, true, true],
      [false, true, false],
      // An older host would merge as its saved account, whatever the dialog sent.
      [true, undefined, false],
    ])(
      "offers the PR's accounts to merge as (switching: %s, merge as account: %s)",
      (switching, mergeAsAccount, offered) => {
        state.info!.data!.capabilities!.account_switching = switching;
        state.info!.data!.capabilities!.merge_as_account = mergeAsAccount;
        state.info!.data!.accounts = ["work", "personal"].map((login) => ({
          login,
          active: login === "work",
          state: "success",
          host: "github.com",
        }));
        state.info!.data!.selected_account = "work";
        renderPanel();

        // The repository resolved, so only the merge dialog asks for an account.
        expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
        const merge = screen.getByRole("region", { name: "Merge" });
        fireEvent.click(within(merge).getByRole("button", { name: "Merge pull request" }));
        const picker = within(screen.getByRole("dialog")).queryByRole("combobox", {
          name: "Merge as",
        });
        if (offered) {
          expect(picker).toHaveTextContent("work (active)");
        } else {
          expect(picker).toBeNull();
        }
      },
    );

    it("divides the metadata from the description", () => {
      renderPanel();

      const divider = [...document.querySelectorAll('[data-slot="separator"]')].at(-1)!;
      const merge = screen.getByRole("region", { name: "Merge" });
      const description = screen.getByText("Description").closest("section")!;
      expect(
        merge.compareDocumentPosition(divider) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        divider.compareDocumentPosition(description) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    });

    it.each([
      [
        "a view-only collaborator",
        () => {
          state.canEdit = false;
        },
      ],
      [
        "a host without merging",
        () => {
          delete state.info!.data!.capabilities;
        },
      ],
      [
        "a provider that can't merge",
        () => {
          state.info!.data!.capabilities!.merging = false;
        },
      ],
      [
        "a host that doesn't report the merge state",
        () => {
          delete state.info!.data!.pr!.merge_state_status;
        },
      ],
      [
        "a closed PR",
        () => {
          state.info!.data!.pr!.state = "CLOSED";
        },
      ],
      [
        "a merged PR",
        () => {
          state.info!.data!.pr!.state = "MERGED";
        },
      ],
    ])("is hidden for %s", (_case, setup) => {
      setup();
      renderPanel();

      expect(screen.queryByRole("region", { name: "Merge" })).toBeNull();
    });
  });

  it.each([
    ["OPEN", "Open", "text-green-700"],
    ["CLOSED", "Closed", "text-red-700"],
    ["MERGED", "Merged", "text-purple-700"],
  ])("shows a %s status pill beside the PR title", (stateName, label, tone) => {
    state.info!.data!.pr!.state = stateName;
    renderPanel();

    const pill = screen.getByLabelText(`Pull request status: ${label}`);
    expect(pill).toHaveTextContent(label);
    expect(pill).toHaveClass(tone, "h-5", "rounded-full", "border", "text-xs");
    expect(pill.parentElement).toHaveClass("flex-nowrap");
    expect(screen.getByRole("link", { name: /chore: dummy PR/ })).not.toHaveClass("flex-1");
  });

  it("lands on Summary with the description and counts comments on their own tab", async () => {
    state.info!.data!.pr!.body = "## Overview\nThis PR does the thing.";
    state.info!.data!.pr!.comments = [
      {
        author: "octocat",
        body: "Looks good to me!",
        created_at: "2026-09-05T07:32:02Z",
        url: "https://example.com/pr/6000#c1",
      },
    ];
    renderPanel();
    // Summary is the default — the diff sections aren't mounted yet.
    expect(screen.queryByTestId("diff")).toBeNull();
    expect(await screen.findByText(/This PR does the thing\./)).toBeInTheDocument();
    // Comments have their own tab, which shows how many there are.
    expect(screen.queryByText("Looks good to me!")).toBeNull();
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "Summary",
      "Comments 1",
      "Changes",
    ]);

    fireEvent.mouseDown(screen.getByRole("tab", { name: "Comments 1" }));
    expect(screen.getByText("octocat")).toBeInTheDocument();
    expect(screen.getByText("Looks good to me!")).toBeInTheDocument();
    expect(screen.queryByText(/This PR does the thing\./)).toBeNull();
    expect(screen.queryByText("Checks")).toBeNull();
  });

  it("renders GitHub comments in order, including ones without a URL or time", () => {
    const keyWarnings = watchKeyWarnings();
    state.info!.data!.pr!.comments = [
      {
        author: "octocat",
        body: "First",
        created_at: "2026-09-05T07:32:02Z",
        url: "https://example.com/pr/6000#c1",
      },
      {
        author: "octocat",
        body: "Second",
        created_at: "2026-09-05T07:32:02Z",
        url: "https://example.com/pr/6000#c2",
      },
      { author: null, body: "Third", created_at: null, url: null },
      { author: null, body: "Fourth", created_at: null, url: null },
    ];
    renderComments();

    expect(screen.getByRole("tab", { name: "Comments 4" })).toBeInTheDocument();
    expect(commentBodies()).toEqual(["First", "Second", "Third", "Fourth"]);
    expect(keyWarnings()).toEqual([]);
  });

  it.each([
    ["shared suffixes", ["zoe_data", "amy_data", "a-bot", "z-bot"]],
    ["other suffixes", ["build[bot]", "lint[bot]", "zoe_acme", "amy_acme"]],
    ["ordinary usernames", ["ci[bot]", "bob", "alice"]],
  ])("spaces comment colors consistently for %s", (_, orderedAuthors) => {
    const comments = [...orderedAuthors].reverse().map((author) => ({
      author,
      body: `Comment by ${author}`,
      created_at: null,
      url: null,
    }));
    const repeatedAuthor = orderedAuthors[0]!.toUpperCase();
    state.info!.data!.pr!.comments = [
      ...comments,
      { author: repeatedAuthor, body: "Another comment", created_at: null, url: null },
      { author: null, body: "Deleted author", created_at: null, url: null },
    ];
    const assertColors = () => {
      orderedAuthors.forEach((author, index) => {
        expect(screen.getByText(author).previousElementSibling).toHaveStyle({
          backgroundColor: `oklch(0.48 0.13 ${(index * 360) / orderedAuthors.length})`,
          color: "#fff",
        });
      });
      expect(screen.getByText(repeatedAuthor).previousElementSibling).toHaveStyle({
        backgroundColor: "oklch(0.48 0.13 0)",
      });
      expect(screen.getByText("unknown").previousElementSibling).not.toHaveAttribute("style");
    };
    const view = renderComments();
    assertColors();
    view.unmount();
    state.info!.data!.pr!.comments.reverse();
    renderComments();
    assertColors();
  });

  it("shows a github.com commenter's picture, and initials elsewhere or for a bot", () => {
    // jsdom never loads images; a finished one lets the avatar swap its initial for it.
    vi.stubGlobal(
      "Image",
      class {
        complete = true;
        naturalWidth = 64;
        addEventListener() {}
        removeEventListener() {}
      },
    );
    state.info!.data!.pr!.url = "https://github.com/acme/app/pull/6000";
    state.info!.data!.pr!.comments = [
      { author: "octocat", body: "Looks good", created_at: null, url: null },
      { author: "renovate[bot]", body: "Rebased", created_at: null, url: null },
    ];
    const card = (author: string) => screen.getByText(author).closest("li")!;
    const view = renderComments();
    expect(card("octocat").querySelector("img")).toHaveAttribute(
      "src",
      "https://avatars.githubusercontent.com/octocat?s=64",
    );
    expect(card("renovate[bot]").querySelector("img")).toBeNull();
    expect(within(card("renovate[bot]")).getByText("R")).toBeInTheDocument();
    view.unmount();

    state.info!.data!.pr!.url = "https://gitlab.example.com/acme/app/-/merge_requests/6000";
    renderComments();
    expect(card("octocat").querySelector("img")).toBeNull();
    expect(within(card("octocat")).getByText("O")).toBeInTheDocument();
  });

  it("interleaves commits and force pushes with comments without inflating their count", () => {
    const keyWarnings = watchKeyWarnings();
    state.info!.data!.pr!.comments = [
      { author: "reviewer", body: "Please update", created_at: "2026-09-05T08:00:00Z", url: null },
      { author: "reviewer", body: "Looks good", created_at: "2026-09-05T10:00:00Z", url: null },
      { author: null, body: "Undated comment", created_at: null, url: null },
    ];
    state.info!.data!.pr!.timeline_events = [
      {
        id: "push-1",
        kind: "force_push",
        author: "octocat",
        created_at: "2026-09-05T09:00:00Z",
        sha: "bbbbbbb222222",
        previous_sha: "aaaaaaa111111",
        url: "https://github.com/acme/app/commit/bbbbbbb222222",
      },
      {
        id: "commit-1",
        kind: "commit",
        author: "octocat",
        created_at: "2026-09-05T07:00:00Z",
        sha: "aaaaaaa111111",
        url: "https://github.com/acme/app/pull/6000/commits/aaaaaaa111111",
        message: "Add the feature",
      },
    ];
    const view = renderComments();
    const rows = screen.getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent("octocatcommittedaaaaaaa");
    expect(rows[0]).toHaveTextContent("Add the feature");
    expect(rows[1]).toHaveTextContent("Please update");
    expect(rows[2]).toHaveTextContent("octocatforce-pushedfrom aaaaaaatobbbbbbb");
    expect(rows[3]).toHaveTextContent("Looks good");
    expect(rows[4]).toHaveTextContent("Undated comment");
    expect(rows[2]!.querySelector("time")).toHaveAttribute("dateTime", "2026-09-05T09:00:00Z");
    expect(rows[2]!.querySelector("time")).toHaveAttribute(
      "title",
      expect.stringContaining("2026"),
    );
    expect(screen.getByRole("link", { name: "Open commit aaaaaaa on GitHub" })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/6000/commits/aaaaaaa111111",
    );
    expect(screen.getByRole("link", { name: "Open commit bbbbbbb on GitHub" })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/commit/bbbbbbb222222",
    );
    expect(screen.getByRole("tab", { name: "Comments 3" })).toBeInTheDocument();
    state.info!.data!.pr!.timeline_events.push({
      id: "commit-2",
      kind: "commit",
      author: "octocat",
      created_at: "2026-09-05T08:30:00Z",
      sha: "ccccccc333333",
      url: null,
      message: "Address review",
    });
    view.rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByText("Looks good").closest("li")).toBe(rows[3]);
    expect(screen.getByText("Address review")).toBeInTheDocument();
    expect(keyWarnings()).toEqual([]);
  });

  it.each(["https://example.com/pr/6000", "javascript:alert(1)", "data:text/html,unsafe"])(
    "keeps incomplete history visible and validates its link: %s",
    (prUrl) => {
      state.info!.data!.pr!.url = prUrl;
      state.info!.data!.pr!.timeline_events = [
        {
          id: "push-1",
          kind: "force_push",
          author: null,
          created_at: null,
          sha: null,
          url: null,
        },
      ];
      state.info!.data!.pr!.timeline_partial = true;
      renderComments();
      expect(screen.getByRole("listitem")).toHaveTextContent("unknownforce-pushedthe branch");
      expect(screen.getByRole("status")).toHaveTextContent(
        "Some commit and push history is unavailable.",
      );
      if (prUrl.startsWith("https://")) {
        expect(screen.getByRole("link", { name: "View on GitHub" })).toHaveAttribute("href", prUrl);
      } else {
        expect(screen.queryByRole("link", { name: "View on GitHub" })).toBeNull();
      }
      expect(screen.queryByText("No comments yet.")).toBeNull();
      expect(screen.getByRole("tab", { name: "Comments" })).toBeInTheDocument();
    },
  );

  it("shows empty states when the PR has no body or comments", () => {
    // The default fixture carries neither a body nor comments.
    renderPanel();
    expect(screen.getByText("No description provided.")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();

    const commentsTab = screen.getByRole("tab", { name: "Comments" });
    expect(commentsTab).toHaveTextContent(/^Comments\s*$/);
    fireEvent.mouseDown(commentsTab);
    expect(screen.getByText("No comments yet.")).toBeInTheDocument();
  });

  it("marks incomplete checks and comments without claiming they are empty", () => {
    state.info!.data!.pr!.checks = {
      passing: 0,
      failing: 0,
      pending: 0,
      total: 0,
      runs: [],
      partial: true,
    };
    state.info!.data!.pr!.comments_partial = true;
    renderPanel();

    expect(screen.getByText("Checks")).toBeInTheDocument();
    expect(screen.getByText(/Some checks are unavailable/)).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Comments" }));
    expect(screen.getByText("Some comments are unavailable.")).toBeInTheDocument();
    expect(screen.queryByText("No comments yet.")).not.toBeInTheDocument();
  });

  it("explains unreadable checks instead of showing empty counts", () => {
    // The token read the PR but GitHub refused its check runs.
    state.info!.data!.pr!.checks = { passing: 0, failing: 0, pending: 0, total: 0, runs: [] };
    state.info!.data!.pr!.checks_supported = false;
    renderPanel();

    expect(screen.getByText("Checks")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Checks can’t be read with this GitHub token. Fine-grained personal access tokens can’t read check runs; use a classic token or a GitHub App.",
    );
    expect(screen.queryByText(/Some checks are unavailable/)).toBeNull();
    expect(
      screen.queryByRole("button", { name: /passed|failed|pending|cancelled|skipped/ }),
    ).toBeNull();
    expect(screen.getByText("No description provided.")).toBeInTheDocument();
  });

  it("retains loaded comments while indicating that more could not be fetched", () => {
    state.info!.data!.pr!.comments_partial = true;
    state.info!.data!.pr!.comments = [
      { author: "reviewer", body: "Loaded comment", created_at: null, url: null },
    ];
    renderComments();

    expect(screen.getByRole("tab", { name: "Comments 1+" })).toBeInTheDocument();
    expect(screen.getByText("Loaded comment")).toBeInTheDocument();
    expect(screen.getByText("Some comments are unavailable.")).toBeInTheDocument();
  });

  it("shows lookup warnings instead of reporting that no request exists", () => {
    state.info!.data!.pr = null;
    state.info!.data!.warnings = ["Request lookup failed. Try again shortly."];
    renderPanel();

    expect(screen.getByRole("status")).toHaveTextContent(
      "Request lookup failed. Try again shortly.",
    );
    expect(screen.queryByText("No PR linked to this session")).not.toBeInTheDocument();
  });

  it("keeps the no-PR state and linking available when another provider fails", () => {
    state.info!.data!.pr = null;
    state.info!.data!.tracking_available = true;
    state.info!.data!.discovery_warnings = ["GitLab discovery failed. Refresh to retry."];
    renderPanel();

    expect(screen.getByText("No PR linked to this session")).toBeInTheDocument();
    // The empty state shows the panel title, with no provider to name.
    expect(screen.getByRole("heading", { name: "Pull Requests" })).not.toHaveAttribute("title");
    expect(screen.getByText("Pull Requests")).not.toHaveClass("sr-only");
    expect(screen.queryByTitle("GitHub")).toBeNull();
    expect(screen.getByRole("button", { name: "Link a PR" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("GitLab discovery failed.");
    expect(screen.queryByText("Pull requests aren’t available.")).not.toBeInTheDocument();
  });

  it("reveals the stacked diff after switching to the Changes tab", async () => {
    renderPanel();
    expect(screen.queryByTestId("diff")).toBeNull();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
    const diffs = await screen.findAllByTestId("diff");
    expect(diffs.map((d) => d.getAttribute("data-path"))).toEqual(["hello.py", "src/app.ts"]);
    // Checks live on the Summary tab, so they're gone once Changes is active.
    expect(screen.queryByText("Checks")).toBeNull();
  });

  it("keys viewed marks by the selected PR's identity and pinned head", async () => {
    const url = state.info!.data!.pr!.url;
    const selected = {
      url,
      host: "example.com",
      repository: "acme/app",
      number: 6000,
      relationship: "created" as const,
    };
    state.info!.data!.pr!.head_sha = "head";
    state.info!.data!.selected_pr_url = url;
    state.info!.data!.prs = [selected];
    // The list's head is pinned, so the mock carries it as an extra field.
    Object.assign(state.changes!.data!, { head_sha: "head" });
    state.diff = { ...state.diff!, head_sha: "head" };
    renderChanges();

    fireEvent.click(await screen.findByRole("checkbox", { name: "Viewed hello.py" }));
    const key = viewedStorageKey(window.location.origin, "alice", selected);
    expect(localStorage.getItem(key)).toContain("hello.py");
  });

  it("stacks a diff section per changed file", async () => {
    renderChanges();
    const diffs = await screen.findAllByTestId("diff");
    expect(diffs.map((d) => d.getAttribute("data-path"))).toEqual(["hello.py", "src/app.ts"]);
    // index.css binds @pierre/diffs' font variables on this class; outside it the
    // shadow stylesheet falls back to a fixed 13px that ignores the Interface font size.
    for (const diff of diffs) expect(diff.closest(".github-diff-stack")).not.toBeNull();
  });

  it("jumps to and expands a file's section when its sidebar row is clicked", async () => {
    renderChanges();
    await screen.findAllByTestId("diff");
    fireEvent.click(screen.getByRole("button", { name: /app\.ts/, expanded: true }));
    expect(screen.getAllByTestId("diff").map((d) => d.getAttribute("data-path"))).toEqual([
      "hello.py",
    ]);
    // Both the sidebar row and the section header are buttons matching the
    // name; the sidebar row (which scrolls) is first in the DOM.
    const row = screen.getAllByRole("button", { name: /app\.ts/ })[0];
    fireEvent.click(row);
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "start" });
    expect(screen.getByRole("button", { name: /app\.ts/, expanded: true })).toBeInTheDocument();
    expect(screen.getAllByTestId("diff")).toHaveLength(2);
  });

  it("collapses a jumped-to file from its header and keeps collapse across tabs", async () => {
    renderChanges();
    await screen.findAllByTestId("diff");
    fireEvent.click(screen.getByRole("button", { name: /app\.ts/, expanded: true }));
    fireEvent.click(screen.getAllByRole("button", { name: /app\.ts/ })[0]);
    expect(screen.getAllByTestId("diff")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Collapse all diffs" })).toBeInTheDocument();
    // The jump expanded the file only temporarily; one header click closes it again.
    fireEvent.click(screen.getByRole("button", { name: /app\.ts/, expanded: true }));
    expect(
      fileRowButtons(/app\.ts/).find((b) => b.getAttribute("aria-expanded") === "false"),
    ).toBeInTheDocument();

    fireEvent.mouseDown(screen.getByRole("tab", { name: "Summary" }));
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
    await screen.findAllByTestId("diff");
    expect(
      fileRowButtons(/app\.ts/).find((b) => b.getAttribute("aria-expanded") === "false"),
    ).toBeInTheDocument();
  });

  it("collapses a file's diff when its section header is clicked", async () => {
    renderChanges();
    expect(await screen.findAllByTestId("diff")).toHaveLength(2);
    // The section header carries aria-expanded; the sidebar row doesn't.
    const header = screen.getByRole("button", { name: /app\.ts/, expanded: true });
    fireEvent.click(header);
    // Only the other file's diff remains rendered.
    const remaining = screen.getAllByTestId("diff");
    expect(remaining.map((d) => d.getAttribute("data-path"))).toEqual(["hello.py"]);
  });

  it("collapses and expands every diff from the toolbar", async () => {
    renderChanges();
    expect(await screen.findAllByTestId("diff")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Collapse all diffs" }));
    expect(screen.queryAllByTestId("diff")).toHaveLength(0);
    // The same button now offers the inverse action.
    fireEvent.click(screen.getByRole("button", { name: "Expand all diffs" }));
    expect(screen.getAllByTestId("diff")).toHaveLength(2);

    // A file revealed by a jump counts as expanded, and collapse all closes it.
    fireEvent.click(screen.getByRole("button", { name: "Collapse all diffs" }));
    fireEvent.click(screen.getAllByRole("button", { name: /app\.ts/ })[0]);
    expect(screen.getAllByTestId("diff")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Collapse all diffs" }));
    expect(screen.queryAllByTestId("diff")).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Expand all diffs" })).toBeInTheDocument();
  });

  it("hides and shows the file sidebar from the toolbar", async () => {
    renderChanges();
    await screen.findAllByTestId("diff");
    // hello.py appears as a sidebar jump row and as a section header.
    expect(fileRowButtons(/hello\.py/)).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Hide file list" }));
    // Sidebar gone → only the section header remains.
    expect(fileRowButtons(/hello\.py/)).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Show file list" }));
    expect(fileRowButtons(/hello\.py/)).toHaveLength(2);
  });

  it("toggles the diff layout between unified and split", async () => {
    renderChanges();
    await screen.findAllByTestId("diff");
    // Defaults to unified, so the toggle offers split; clicking flips its label.
    fireEvent.click(screen.getByRole("button", { name: "Switch to split view" }));
    expect(screen.getByRole("button", { name: "Switch to unified view" })).toBeInTheDocument();
  });

  it("groups the sidebar into a folder tree, compacting single-child chains", async () => {
    state.changes = {
      data: {
        available: true,
        data: [
          file("omnigent/runner/app.py", "modified"),
          file("omnigent/runner/util.py", "created"),
        ],
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderChanges();
    // The lone omnigent → runner chain collapses to a single "omnigent/runner"
    // folder row (exact name; the diff section headers carry the full path).
    expect(await screen.findByRole("button", { name: "omnigent/runner" })).toBeInTheDocument();
    // Each file shows as a leaf keyed by its basename.
    expect(screen.getAllByRole("button", { name: /app\.py/ }).length).toBeGreaterThan(0);
    expect(screen.getAllByRole("button", { name: /util\.py/ }).length).toBeGreaterThan(0);
  });

  it("truncates a long file name in the sidebar tree from its middle, keeping its start", async () => {
    state.changes = {
      data: { available: true, data: [file("src/DataModelHandler.scala", "modified")] },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderChanges();
    await screen.findByRole("button", { name: "src" });
    // The section header carries aria-expanded; the sidebar row doesn't.
    const row = fileRowButtons(/DataModelHandler\.scala/).find(
      (button) => !button.hasAttribute("aria-expanded"),
    )!;
    const start = within(row).getByText("DataModelHandler.");
    expect(start).toHaveClass("truncate");
    expect(start.closest('[class~="[direction:rtl]"]')).toBeNull();
    expect(within(row).getByText("scala")).toBeInTheDocument();
  });

  it("collapses a folder to hide its files in the sidebar tree", async () => {
    state.changes = {
      data: {
        available: true,
        data: [file("omnigent/runner/app.py", "modified")],
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderChanges();
    const folder = await screen.findByRole("button", { name: "omnigent/runner" });
    // Before collapse: the sidebar leaf + the diff section header both match.
    expect(fileRowButtons(/app\.py/)).toHaveLength(2);
    fireEvent.click(folder);
    // After collapse: only the diff section header remains (sidebar leaf gone).
    expect(fileRowButtons(/app\.py/)).toHaveLength(1);
  });

  it("shows a pure rename as a note with an old → new header", async () => {
    state.changes = {
      data: { available: true, data: [file("omnigent/new_name.py", "renamed")] },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    state.parsedFiles = [
      { name: "omnigent/new_name.py", prevName: "omnigent/old_name.py", type: "rename-pure" },
    ];
    renderChanges();
    // No diff body for a 100%-similarity rename — a note instead.
    expect(await screen.findByText("File renamed without changes.")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
    // The section header reads old → new.
    expect(
      screen.getByRole("button", {
        name: /omnigent\/old_name\.py\s*→\s*omnigent\/new_name\.py/,
      }),
    ).toBeInTheDocument();
  });

  it("renders a non-git workspace message without a PR body", () => {
    state.info = {
      data: { object: "session.github.info", available: false, reason: "not_a_git_repo" },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderPanel();
    expect(screen.getByText("Not a git repository")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it("names a checkout with no remote instead of pointing at sign-in", () => {
    state.info = {
      data: {
        object: "session.github.info",
        available: true,
        reason: "no_remote",
        branch: "main",
        gh_available: true,
        authenticated: false,
        repo: null,
        pr: null,
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderPanel();
    expect(screen.getByText("This checkout has no remote")).toBeInTheDocument();
    expect(screen.getByText("git remote add origin <url>")).toBeInTheDocument();
    expect(screen.queryByText(/sign/i)).toBeNull();
    expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
  });

  it("prompts to update the host when it predates the GitHub route", () => {
    // fetchPullRequestInfo synthesizes this payload with no provider.
    state.info = {
      data: {
        object: "session.github.info",
        available: false,
        reason: "host_outdated",
        provider: null,
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderPanel();
    expect(screen.getByText("Update your host to use the Pull Requests tab")).toBeInTheDocument();
    expect(screen.getByText(/0\.13\.0 or later/)).toBeInTheDocument();
    expect(screen.queryByText(/GitHub/)).toBeNull();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it("prompts to install the GitHub CLI when gh is missing", () => {
    state.info!.data!.gh_available = false;
    renderPanel();
    expect(screen.getByText("GitHub CLI not found")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it("prompts to check gh auth when the upstream repo can't be resolved", () => {
    // Signed in, but `gh repo view` failed → no repo resolved.
    state.info!.data!.authenticated = true;
    state.info!.data!.repo = null;
    renderPanel();
    expect(screen.getByText("Can’t reach the upstream repo")).toBeInTheDocument();
    expect(screen.getByText(/gh auth status/)).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it.each([1, 2])("offers the stored PR in the empty state with %i GitHub accounts", (count) => {
    const url = "https://github.com/acme/app/pull/6000";
    const info = state.info!.data!;
    info.pr = null;
    info.repo = null;
    info.tracking_available = true;
    info.selected_pr_url = url;
    info.prs = [
      { url, host: "github.com", repository: "acme/app", number: 6000, relationship: "created" },
    ];
    info.accounts = ["personal", "work"].slice(0, count).map((login) => ({
      login,
      active: login === "personal",
      state: "success",
      host: "github.com",
    }));
    info.selected_account = "personal";
    renderPanel();
    const emptyState = screen.getByText("Can’t reach the upstream repo").parentElement;
    const link = screen.getByRole("link", { name: "Open the PR on GitHub" });
    expect(emptyState).toContainElement(link);
    expect(emptyState).toContainElement(screen.getByText("or", { exact: true }));
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("target", "_blank");
    const account = screen.queryByRole("combobox", { name: "GitHub account" });
    if (count > 1) {
      expect(emptyState).toContainElement(account);
      expect(
        account!.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    } else {
      expect(account).toBeNull();
    }
  });

  it("names an extensible provider's account selector", () => {
    const info = state.info!.data!;
    info.repo = null;
    info.provider = "forge";
    info.provider_display = {
      id: "forge",
      display_name: "Example Forge",
      request_name: "pull request",
      number_prefix: "#",
    };
    info.auth = {
      authenticated: true,
      cli: { name: "forge", available: true },
      hint: null,
      accounts: ["personal", "work"].map((login) => ({
        login,
        active: login === "personal",
        state: "success",
        host: "forge.example.test",
      })),
      selected_account: "personal",
    };
    info.capabilities = {
      account_switching: true,
      base_remote_selection: false,
      line_counts: true,
      linked_pr_diff: true,
    };
    renderPanel();
    expect(screen.getByRole("combobox", { name: "Example Forge account" })).toBeInTheDocument();
  });

  it("hides the account selector when the provider can't switch accounts", () => {
    const info = state.info!.data!;
    info.repo = null;
    info.accounts = ["personal", "work"].map((login) => ({
      login,
      active: login === "personal",
      state: "success",
      host: "github.com",
    }));
    info.selected_account = "personal";
    info.capabilities = {
      account_switching: false,
      base_remote_selection: true,
      line_counts: true,
      linked_pr_diff: true,
    };
    renderPanel();
    expect(screen.getByText("Can’t reach the upstream repo")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
  });

  it("names the remote host when no provider supports the remote", () => {
    state.info = {
      data: {
        object: "session.github.info",
        available: false,
        reason: "unsupported_remote",
        remote_host: "git.example.com",
        provider: null,
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderPanel();
    expect(screen.getByText("No supported remote")).toBeInTheDocument();
    expect(screen.getByText("git.example.com")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
    // The header carries no provider glyph, whether or not one serves the workspace.
    const heading = screen.getByRole("heading", { name: "Pull Requests" });
    expect(heading.querySelector("svg")).toBeNull();
    expect(screen.queryByText("GitHub")).toBeNull();
  });

  it.each(["git.example.com", "github.com-work"])(
    "shows provider setup for unrecognized host %s",
    (remoteHost) => {
      state.info = {
        data: {
          object: "session.github.info",
          available: false,
          reason: "unsupported_remote",
          remote_host: remoteHost,
          provider: null,
        },
        isLoading: false,
        error: null,
        isFetching: false,
      };
      renderPanel();
      // A second line under the sentence about the host; commands are set as code.
      const hint = screen.getByText(/couldn’t identify the git provider/);
      const note = screen.getByText(/On the execution host, run/);
      expect(note).not.toBe(hint);
      expect(hint.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(note).toHaveTextContent(
        `On the execution host, run glab auth login --hostname ${remoteHost} for GitLab or gh auth login --hostname ${remoteHost} for GitHub Enterprise.`,
      );
      expect(screen.getByText(`glab auth login --hostname ${remoteHost}`)).toHaveClass("font-mono");
      expect(screen.getByText(`gh auth login --hostname ${remoteHost}`)).toHaveClass("font-mono");
      expect(note).toHaveTextContent(
        "For a GitHub SSH alias, run git config --local omnigent.gitprovider github in this checkout, then refresh for installation or sign-in help.",
      );
      expect(screen.getByText("git config --local omnigent.gitprovider github")).toHaveClass(
        "font-mono",
      );
    },
  );

  it("leaves out the sign-in line when the remote's host is unknown", () => {
    state.info = {
      data: {
        object: "session.github.info",
        available: false,
        reason: "unsupported_remote",
        provider: null,
      },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderPanel();
    expect(
      screen.getByText("Omnigent couldn’t identify this workspace’s git provider."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/GitHub Enterprise/)).toBeNull();
    expect(screen.queryByText(/gh auth login/)).toBeNull();
    expect(screen.queryByText(/glab auth login/)).toBeNull();
  });

  describe("header when no provider is known", () => {
    const neutralHeading = () => {
      const heading = screen.getByRole("heading", { name: "Pull Requests" });
      expect(heading.querySelector("svg")).toBeNull();
      expect(screen.queryByText(/GitHub/)).toBeNull();
    };

    it("is neutral while the first load runs", () => {
      state.info = { isLoading: true, error: null, isFetching: true };
      renderPanel();
      expect(screen.getByText("Loading pull requests…")).toBeInTheDocument();
      neutralHeading();
    });

    it("is neutral when the first load fails", () => {
      state.info = { isLoading: false, error: new Error("boom"), isFetching: false };
      renderPanel();
      expect(screen.getByText("Couldn’t load pull request info: boom")).toBeInTheDocument();
      neutralHeading();
    });

    it("is neutral while the runner is offline", () => {
      state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
      renderPanel();
      expect(screen.getByText(/The agent is asleep/)).toBeInTheDocument();
      neutralHeading();
    });

    it("is neutral when the host is outdated", () => {
      state.info = {
        data: {
          object: "session.github.info",
          available: false,
          reason: "host_outdated",
          provider: null,
        },
        isLoading: false,
        error: null,
        isFetching: false,
      };
      renderPanel();
      neutralHeading();
    });

    it("says pull requests are unavailable without naming a provider", () => {
      state.info = {
        data: {
          object: "session.github.info",
          available: false,
          reason: "no_os_env",
          provider: null,
        },
        isLoading: false,
        error: null,
        isFetching: false,
      };
      renderPanel();
      expect(screen.getByText("Pull requests aren’t available")).toBeInTheDocument();
      expect(screen.getByText(/no pull request information/)).toBeInTheDocument();
      neutralHeading();
    });

    it.each([undefined, null, "github", "example_forge"])(
      "is neutral in a non-git workspace when the host's provider is %j",
      (provider) => {
        state.info = {
          data: {
            object: "session.github.info",
            available: false,
            reason: "not_a_git_repo",
            provider,
          },
          isLoading: false,
          error: null,
          isFetching: false,
        };
        renderPanel();
        expect(screen.getByText("Not a git repository")).toBeInTheDocument();
        neutralHeading();
      },
    );

    it("is neutral above the PR picker in a non-git workspace", () => {
      const url = "https://github.com/acme/app/pull/6000";
      state.info = {
        data: {
          object: "session.github.info",
          available: false,
          reason: "not_a_git_repo",
          tracking_available: true,
          selected_pr_url: url,
          prs: [
            OTHER_PR,
            {
              url,
              host: "github.com",
              repository: "acme/app",
              number: 6000,
              relationship: "created",
            },
          ],
        },
        isLoading: false,
        error: null,
        isFetching: false,
      };
      renderPanel();
      const heading = screen.getByRole("heading", { name: "Pull Requests" });
      expect(heading.querySelector("svg")).toBeNull();
      expect(screen.queryByText("GitHub")).toBeNull();
      // The picker names the PR in its own provider's style; the header does not.
      expect(screen.getByRole("list", { name: "Pull requests" })).toHaveTextContent(
        "acme/app #6000",
      );
    });

    it("keeps naming GitHub for a host that omits the provider", () => {
      // The default fixture is a ready payload with no `provider`.
      renderPanel();
      // The heading stays neutral; GitHub is named beside the PR's own title.
      expect(screen.getByRole("heading", { name: "Pull Requests" })).toBeInTheDocument();
      const provider = screen.getByTitle("GitHub");
      expect(provider).toHaveTextContent("GitHub");
      expect(provider.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
    });

    it("names a switched-to PR's own provider, and stays neutral while it loads", () => {
      const url = "https://forge.example.test/contoso/web/_git/app/pullrequest/7";
      state.info!.data = {
        ...state.info!.data!,
        provider: "example_forge",
        provider_display: FORGE_DISPLAY,
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          OTHER_PR,
          {
            url,
            host: "forge.example.test",
            repository: "contoso/web/app",
            number: 7,
            relationship: "created",
            provider: "example_forge",
            provider_display: FORGE_DISPLAY,
          },
        ],
      };
      const { rerender } = renderPanel();
      fireEvent.click(
        screen.getByRole("button", { name: /^(?!Actions for).*contoso\/web\/app !7$/ }),
      );
      expect(screen.getByTitle("Example Forge")).toHaveTextContent("Example Forge");
      // Mid-switch there's no request to name, and the header never named one.
      state.info = { isLoading: true, error: null, isFetching: true };
      rerender(<PullRequestPanel conversationId="conv_1" />);
      expect(screen.getByText("Loading pull requests…")).toBeInTheDocument();
      expect(screen.getByRole("heading", { name: "Pull Requests" })).toBeInTheDocument();
      expect(screen.queryByTitle("Example Forge")).toBeNull();
    });
  });

  describe("with a provider the panel has no copy for", () => {
    const gitlab = (auth: Partial<PullRequestAuth>): PullRequestInfo => ({
      object: "session.github.info",
      available: true,
      provider: "gitlab",
      auth: {
        authenticated: true,
        hint: null,
        cli: { name: "glab", available: true },
        accounts: [
          { login: "personal", active: true, state: "success", host: "gitlab.com" },
          { login: "work", active: false, state: "success", host: "gitlab.com" },
        ],
        selected_account: "personal",
        ...auth,
      },
      capabilities: {
        account_switching: false,
        base_remote_selection: false,
        line_counts: true,
        linked_pr_diff: false,
      },
      branch: "test/pr-view",
      repo: null,
      pr: null,
    });

    it("uses the generic label and names the missing CLI", () => {
      state.info!.data = gitlab({ authenticated: false, cli: { name: "glab", available: false } });
      renderPanel();
      expect(screen.getByRole("heading", { name: "Pull Requests" })).not.toHaveAttribute("title");
      // No PR to hang the provider off, so the empty state's copy names it.
      expect(screen.getByText("gitlab CLI not found")).toBeInTheDocument();
      expect(screen.getByText("glab")).toHaveClass("font-mono");
      expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
      expect(screen.queryByText(/GitHub/)).toBeNull();
    });

    it("shows a GitLab merge request authenticated by a token without a CLI", () => {
      const { repo, pr } = state.info!.data!;
      state.info!.data = {
        ...gitlab({ cli: null }),
        repo,
        pr: { ...pr!, url: "https://git.example.com/acme/app/-/merge_requests/6000" },
      };
      renderPanel();
      expect(screen.getByText("chore: dummy PR")).toBeInTheDocument();
      expect(screen.queryByText(/CLI not found/)).toBeNull();
    });

    it("shows the GitLab token error without asking to install a CLI", () => {
      state.info!.data = gitlab({
        authenticated: false,
        cli: null,
        hint: "Check `GITLAB_TOKEN` on the execution host.",
      });
      renderPanel();
      expect(screen.getByText("Can’t reach the upstream repo")).toBeInTheDocument();
      expect(screen.getByText("GITLAB_TOKEN")).toHaveClass("font-mono");
      expect(screen.queryByText(/CLI not found/)).toBeNull();
    });

    it("shows the host's sign-in hint when the repo can't be reached", () => {
      state.info!.data = gitlab({
        authenticated: false,
        hint: "Run `glab auth login` on the host.",
      });
      renderPanel();
      expect(screen.getByText("Can’t reach the upstream repo")).toBeInTheDocument();
      expect(screen.getByText("glab auth login")).toHaveClass("font-mono");
      expect(screen.queryByText(/gh auth status/)).toBeNull();
      expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
    });
  });

  describe("with Example Forge", () => {
    const prUrl = "https://forge.example.test/contoso/web/_git/app/pullrequest/7";
    const auth = (over: Partial<PullRequestAuth> = {}): PullRequestAuth => ({
      authenticated: true,
      hint: "Run `forge login` on the host, or set `FORGE_TOKEN`.",
      cli: { name: "forge", available: true },
      accounts: null,
      selected_account: null,
      ...over,
    });
    const forge = (over: Partial<PullRequestInfo> = {}): PullRequestInfo => ({
      object: "session.github.info",
      available: true,
      provider: "example_forge",
      provider_display: FORGE_DISPLAY,
      auth: auth(),
      capabilities: {
        account_switching: false,
        base_remote_selection: false,
        line_counts: false,
        linked_pr_diff: false,
      },
      branch: "feat/widget",
      base_ref: "main",
      repo: { name_with_owner: "contoso/web/app" },
      pr: {
        number: 7,
        title: "Add the widget",
        state: "OPEN",
        url: prUrl,
        is_draft: false,
        author: "dev",
        base_ref: "main",
        head_ref: "feat/widget",
        checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
      },
      ...over,
    });
    const association = (over: Partial<PullRequestAssociation> = {}): PullRequestAssociation => ({
      url: prUrl,
      host: "forge.example.test",
      repository: "contoso/web/app",
      number: 7,
      relationship: "created",
      provider: "example_forge",
      provider_display: FORGE_DISPLAY,
      ...over,
    });

    it("shows the provider, the repo, and a !-prefixed PR with no account selector", () => {
      state.info!.data = forge();
      renderPanel();
      const provider = screen.getByTitle("Example Forge");
      expect(provider.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
      expect(screen.getByText(/contoso\/web\/app/)).toBeInTheDocument();
      expect(screen.getByText("!7")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: /Add the widget/ })).toHaveAttribute("href", prUrl);
      expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
      expect(screen.queryByText(/GitHub/)).toBeNull();
    });

    it("labels linked PRs with a !, leaving out forge.example.test but not other hosts", async () => {
      const other = "https://other.example.test/fabrikam/api/_git/svc/pullrequest/12";
      state.info!.data = forge({
        tracking_available: true,
        selected_pr_url: prUrl,
        prs: [
          association({ title: "Add the widget" }),
          association({
            url: other,
            host: "other.example.test",
            repository: "fabrikam/api/svc",
            number: 12,
            relationship: "inferred",
          }),
        ],
      });
      renderPanel();
      fireEvent.click(screen.getByRole("button", { name: "Link a PR" }));
      expect(screen.getByRole("textbox", { name: "Pull request URL" })).toHaveAttribute(
        "placeholder",
        "Pull request URL",
      );
      const picker = screen.getByRole("list", { name: "Pull requests" });
      expect(picker).toHaveTextContent("Add the widget !7");
      expect(
        screen.getByRole("button", {
          name: "other.example.test/fabrikam/api/svc !12 (from branch)",
        }),
      ).toBeVisible();
    });

    it("goes straight to the PR when signed in without the Example Forge CLI", () => {
      state.info!.data = forge({ auth: auth({ cli: { name: "forge", available: false } }) });
      renderPanel();
      expect(screen.getByText("Add the widget")).toBeInTheDocument();
      expect(screen.queryByText("Example Forge CLI not found")).toBeNull();
    });

    it("prompts to install the Example Forge CLI, or set a token, when signed out without it", () => {
      state.info!.data = forge({
        auth: auth({ authenticated: false, cli: { name: "forge", available: false } }),
      });
      renderPanel();
      expect(screen.getByText("Example Forge CLI not found")).toBeInTheDocument();
      expect(screen.getByText("forge")).toHaveClass("font-mono");
      expect(screen.getByText("forge login")).toHaveClass("font-mono");
      expect(screen.getByText("FORGE_TOKEN")).toHaveClass("font-mono");
      expect(screen.queryByTestId("diff")).toBeNull();
    });

    it("shows the Example Forge sign-in hint when the repo can't be reached", () => {
      state.info!.data = forge({ auth: auth({ authenticated: false }), repo: null, pr: null });
      renderPanel();
      expect(screen.getByText("Can’t reach the upstream repo")).toBeInTheDocument();
      expect(screen.getByText("forge login")).toHaveClass("font-mono");
      expect(screen.getByText("FORGE_TOKEN")).toHaveClass("font-mono");
      expect(screen.queryByText(/gh auth status/)).toBeNull();
      expect(screen.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
    });

    it("links the stored PR in its own provider's name when no provider serves the remote", () => {
      state.info!.data = {
        object: "session.github.info",
        available: false,
        reason: "unsupported_remote",
        remote_host: "gitlab.com",
        provider: null,
        tracking_available: true,
        selected_pr_url: prUrl,
        prs: [association()],
      };
      renderPanel();
      expect(screen.getByText("No supported remote")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Open the PR on Example Forge" })).toHaveAttribute(
        "href",
        prUrl,
      );
    });

    describe("comment and check lists", () => {
      // Every comment in one discussion thread carries the thread's URL.
      const threadUrl = `${prUrl}?discussionId=3`;
      const comment = (over: Partial<PullRequestComment>): PullRequestComment => ({
        author: "Ada Lovelace",
        author_id: "u-ada",
        body: "",
        created_at: "2026-09-05T07:32:02.100Z",
        url: threadUrl,
        ...over,
      });
      const withPr = (over: Partial<PullRequest>): PullRequestInfo =>
        forge({ pr: { ...forge().pr!, ...over } });

      it("renders every comment of a thread whose replies share one URL", () => {
        const keyWarnings = watchKeyWarnings();
        state.info!.data = withPr({
          comments: [
            comment({ body: "Why not reuse the helper?" }),
            comment({
              author: "Grace Hopper",
              author_id: "u-grace",
              body: "It predates the helper.",
              created_at: "2026-09-05T08:01:40.250Z",
            }),
            comment({ body: "Fair, resolving this.", created_at: "2026-09-05T08:15:09.000Z" }),
          ],
        });
        renderComments();

        expect(screen.getByRole("tab", { name: "Comments 3" })).toBeInTheDocument();
        expect(commentBodies()).toEqual([
          "Why not reuse the helper?",
          "It predates the helper.",
          "Fair, resolving this.",
        ]);
        const links = screen.getAllByRole("link", { name: "Open comment on Example Forge" });
        expect(links.map((link) => link.getAttribute("href"))).toEqual([
          threadUrl,
          threadUrl,
          threadUrl,
        ]);
        expect(keyWarnings()).toEqual([]);
      });

      it("keeps comments apart when they match on URL, time, and author", () => {
        const keyWarnings = watchKeyWarnings();
        state.info!.data = withPr({
          comments: [comment({ body: "First of two" }), comment({ body: "Second of two" })],
        });
        renderComments();

        expect(commentBodies()).toEqual(["First of two", "Second of two"]);
        expect(keyWarnings()).toEqual([]);
      });

      it("keeps an unchanged comment card mounted when a poll adds a reply above it", () => {
        const keyWarnings = watchKeyWarnings();
        const first = comment({
          body: "Thread one",
          created_at: "2026-09-05T07:00:00.000Z",
          url: `${prUrl}?discussionId=1`,
        });
        const second = comment({
          author: "Grace Hopper",
          author_id: "u-grace",
          body: "Thread two",
          created_at: "2026-09-05T08:00:00.000Z",
          url: `${prUrl}?discussionId=2`,
        });
        const reply = comment({
          body: "Reply in thread one",
          created_at: "2026-09-05T09:00:00.000Z",
          url: first.url,
        });
        state.info!.data = withPr({ comments: [first, second] });
        const { rerender } = renderComments();
        const card = screen.getByText("Thread two").closest("li");

        // The next poll returns a reply to the first thread, ahead of the second.
        state.info = { ...state.info!, data: withPr({ comments: [first, reply, second] }) };
        rerender(<PullRequestPanel conversationId="conv_1" />);

        expect(commentBodies()).toEqual(["Thread one", "Reply in thread one", "Thread two"]);
        expect(screen.getByText("Thread two").closest("li")).toBe(card);
        expect(keyWarnings()).toEqual([]);
      });

      it("lists every check in the hover card and links only http(s) run URLs, even when checks share a URL or a name", async () => {
        const user = userEvent.setup();
        const keyWarnings = watchKeyWarnings();
        const buildUrl = "https://forge.example.test/contoso/web/_build/results?buildId=41";
        state.info!.data = withPr({
          checks: {
            passing: 5,
            failing: 0,
            pending: 0,
            total: 5,
            runs: [
              { name: "Build", bucket: "passing", url: buildUrl },
              { name: "Lint", bucket: "passing", url: buildUrl },
              { name: "Deploy", bucket: "passing", url: null },
              { name: "Deploy", bucket: "passing", url: null },
              // A status poster controls its target URL, so a script URL must not render.
              { name: "Status", bucket: "passing", url: "javascript:alert(1)" },
            ],
          },
        });
        renderPanel();

        await user.hover(screen.getByRole("button", { name: /5\s*passed/ }));
        const rows = await screen.findAllByRole("listitem");
        expect(rows.map((row) => row.textContent)).toEqual([
          "Build",
          "Lint",
          "Deploy",
          "Deploy",
          "Status",
        ]);
        expect(
          rows.map((row) => within(row).queryByRole("link")?.getAttribute("href") ?? null),
        ).toEqual([buildUrl, buildUrl, null, null, null]);
        expect(within(rows[0]).getByRole("link")).toHaveAttribute("target", "_blank");
        expect(keyWarnings()).toEqual([]);
      });
    });
  });

  it("explains a diff the host can't produce for a PR outside the workspace", async () => {
    state.diff = {
      object: "session.github.pr_diff",
      patch: "",
      unavailable_reason: "pr_outside_workspace",
    };
    renderChanges();
    expect(
      await screen.findByText("Diff unavailable for a PR outside this workspace's repository"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it.each([
    [undefined, "Diff unavailable. Refresh or open the request on its provider."],
    ["The provider truncated this diff.", "The provider truncated this diff."],
  ])("explains provider diff failures (%s)", async (message, expected) => {
    state.diff = {
      object: "session.github.pr_diff",
      patch: "",
      unavailable_reason: "truncated",
      message,
    };
    renderChanges();

    expect(await screen.findByText(expected!)).toBeInTheDocument();
    expect(screen.queryByText(/outside this workspace/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it("reports a failed diff fetch instead of silently rendering empty file sections", async () => {
    state.diff = null;
    state.diffError = new Error("Diff request timed out.");
    renderChanges();

    expect(await screen.findByText("Diff request timed out.")).toBeInTheDocument();
    expect(screen.queryByTestId("diff")).toBeNull();
  });

  it("reports a failed file list without claiming there are no changes", async () => {
    state.changes!.data = undefined;
    state.changes!.error = new Error("Could not load changed files.");
    renderChanges();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load changed files.");
    expect(screen.queryByText("No changes vs base.")).toBeNull();
  });

  it("reports a malformed patch", async () => {
    vi.mocked(parsePatchFiles).mockImplementationOnce(() => {
      throw new Error("bad patch");
    });
    renderChanges();
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t read the PR diff.");
    expect(screen.queryByText("No text diff available for this file.")).toBeNull();
  });

  it("refreshes info, files, diff and the stored PRs even from an error state", async () => {
    state.info!.error = new Error("Request timed out.");
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries").mockResolvedValue();
    onTestFinished(() => invalidate.mockRestore());
    renderPanel();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey?.[0])).toEqual([
      "github-info",
      "github-review-threads",
      "github-changed-files",
      "github-pr-diff",
      "github-pr-commits",
      "github-pr-commit-diff",
      "session-pull-requests",
    ]);
  });

  it("marks an incomplete changed-file list while retaining loaded file diffs", async () => {
    state.changes!.data!.has_more = true;
    renderChanges();

    expect(await screen.findByText("The changed-file list is incomplete.")).toBeInTheDocument();
    expect(screen.getAllByTestId("diff")).toHaveLength(2);
  });

  it.each([false, true])(
    "keeps missing text patches local to their files (all missing: %s)",
    async (allMissing) => {
      const parser = await vi.importActual<typeof DiffsModule>("@pierre/diffs");
      if (!allMissing) vi.mocked(parsePatchFiles).mockImplementationOnce(parser.parsePatchFiles);
      state.changes!.data!.data = [
        file("__init__.py", "created", null, null),
        ...(!allMissing ? [file("widget.py", "modified", 1, 1)] : []),
        file("image.png", "modified", null, null),
      ];
      state.diff = {
        object: "session.github.pr_diff",
        patch: allMissing
          ? ""
          : "diff --git a/widget.py b/widget.py\n--- a/widget.py\n+++ b/widget.py\n@@ -1 +1 @@\n-old\n+new\n",
      };
      const { container } = renderChanges();

      expect(await screen.findAllByText("No text diff available for this file.")).toHaveLength(2);
      for (const path of ["__init__.py", "image.png"]) {
        const section = container.querySelector<HTMLElement>(`[data-github-file="${path}"]`)!;
        expect(within(section).getByText("No text diff available for this file.")).toBeVisible();
        expect(within(section).queryByTestId("diff")).toBeNull();
        expect(within(section).queryByText("+0")).toBeNull();
      }
      expect(screen.queryAllByTestId("diff").map((diff) => diff.dataset.path)).toEqual(
        allMissing ? [] : ["widget.py"],
      );
      expect(screen.queryByText("No changes vs base.")).toBeNull();
      expect(screen.queryByText("The changed-file list is incomplete.")).toBeNull();
    },
  );

  it("reports an unavailable file list without claiming the request has no changes", async () => {
    state.changes!.data = {
      available: true,
      data: [],
      warning: "Changed-file lookup failed.",
    };
    renderChanges();

    expect(await screen.findByText("Changed-file lookup failed.")).toBeInTheDocument();
    expect(screen.getAllByText("Changed files are unavailable.").length).toBeGreaterThan(0);
    expect(screen.queryByText("No changes vs base.")).not.toBeInTheDocument();
  });

  it("shows a no-PR empty state (with the checkout's branch as context) and hides the diff", () => {
    state.info!.data!.pr = null;
    renderPanel();
    expect(screen.getByText("No PR linked to this session")).toBeInTheDocument();
    expect(screen.getByText(/Workspace checkout:/)).toHaveTextContent(
      "Workspace checkout: test/pr-view",
    );
    expect(screen.queryByTestId("diff")).toBeNull();
    expect(screen.queryByRole("button", { name: "Link a PR" })).not.toBeInTheDocument();
  });

  it("offers linking beneath the empty-state description when tracking is available", () => {
    state.info!.data!.pr = null;
    state.info!.data!.prs = [];
    state.info!.data!.tracking_available = true;
    renderPanel();
    const description = screen.getByText(/Pull requests created in this session appear here/);
    const link = screen.getByRole("button", { name: "Link a PR" });
    expect(description.parentElement).toContainElement(link);
    expect(screen.queryByRole("combobox", { name: "Session pull request" })).toBeNull();
    fireEvent.click(link);
    const input = screen.getByRole("textbox", { name: "Pull request URL" });
    expect(description.parentElement).toContainElement(input);
    expect(input).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Link a PR" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("textbox", { name: "Pull request URL" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Link a PR" }));
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Pull request URL" }), {
      key: "Escape",
    });
    expect(screen.queryByRole("textbox", { name: "Pull request URL" })).toBeNull();
    expect(screen.getByRole("button", { name: "Link a PR" })).toBeInTheDocument();
  });

  it("shows someone other than the owner the PRs without the controls that change them", async () => {
    const user = userEvent.setup();
    const pr = state.info!.data!.pr!;
    Object.assign(state.info!.data!, {
      owner_only_changes: true,
      // What the server sends a non-owner: only read capabilities stay on.
      capabilities: {
        account_switching: false,
        base_remote_selection: false,
        line_counts: true,
        linked_pr_diff: true,
        merging: false,
      },
      tracking_available: true,
      prs: [
        OTHER_PR,
        {
          url: pr.url,
          repository: "example/repo",
          host: "github.com",
          number: pr.number,
          relationship: "created",
        },
      ],
    });
    renderPanel();

    expect(
      screen.getByText(/Only the session’s owner can change its pull requests here/),
    ).toHaveTextContent("Open the pull request on GitHub to make changes.");
    expect(screen.queryByRole("button", { name: "Link a PR" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Merge" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Actions for example/repo #6000" }));
    expect(screen.queryByRole("menuitem", { name: "Unlink PR" })).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Copy PR link" })).toBeEnabled();
    await user.keyboard("{Escape}");
  });

  it("keeps a non-owner's PR changes hidden while the host is offline", async () => {
    const user = userEvent.setup();
    const url = "https://github.com/example/one/pull/42";
    state.sessionOwner = false;
    state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
    state.stored.conv_1 = [
      { url, host: "github.com", repository: "example/one", number: 42, relationship: "created" },
      { ...OTHER_PR },
    ];
    renderPanel();

    await screen.findByRole("list", { name: "Pull requests" });
    expect(screen.getByText(/Only the session’s owner can change/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Link a PR/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Actions for example/one #42" }));
    expect(screen.queryByRole("menuitem", { name: "Unlink PR" })).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Copy PR link" })).toBeEnabled();
  });

  it("offers a non-owner no unlink on a PR's details, even while another PR's load", async () => {
    const url = state.info!.data!.pr!.url;
    Object.assign(state.info!.data!, {
      owner_only_changes: true,
      tracking_available: true,
      selected_pr_url: url,
      prs: [
        { url, host: "github.com", repository: "acme/app", number: 6000, relationship: "attached" },
      ],
    });
    // A server that doesn't say who owns the session: only the PR info's marker decides.
    state.sessionOwner = null;
    const { rerender } = renderPanel();
    expect(await screen.findByRole("tab", { name: "Summary" })).toBeVisible();
    expect(screen.getByText(/Only the session’s owner can change/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Unlink PR" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Link a PR" })).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();

    state.info = { isLoading: true, error: null, isFetching: true };
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByText(/Only the session’s owner can change/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Link a PR/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Unlink PR" })).toBeNull();
  });

  it("offers a non-owner no link in the empty state", () => {
    Object.assign(state.info!.data!, {
      pr: null,
      prs: [],
      tracking_available: true,
      owner_only_changes: true,
    });
    renderPanel();
    expect(screen.getByText(/Pull requests created in this session appear here/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Link a PR" })).toBeNull();
    expect(screen.getByText(/Only the session’s owner can change/)).toBeVisible();
  });

  it("shows the diff immediately when its hunks render the threshold's lines", async () => {
    state.parsedFiles = [{ name: "hello.py", hunks: [hunk(LARGE_DIFF_THRESHOLD)] }];
    state.changes = {
      data: { available: true, data: [file("hello.py", "modified")] },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderChanges();
    // Exactly at the threshold: diff renders, no affordance.
    expect(await screen.findByTestId("diff")).toBeInTheDocument();
    expect(screen.queryByText(/Large diff/)).toBeNull();
  });

  it("replaces a file's diff with a large-diff affordance when its hunks exceed the threshold", async () => {
    state.parsedFiles = [
      { name: "hello.py", hunks: [hunk(LARGE_DIFF_THRESHOLD), hunk(1)] },
      { name: "src/app.ts" },
    ];
    renderChanges();
    // The oversized file shows the affordance; the normal file renders its diff.
    expect(await screen.findByText(/Large diff/)).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`${(LARGE_DIFF_THRESHOLD + 1).toLocaleString()}\\s*lines`)),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show diff" })).toBeInTheDocument();
    const diffs = screen.getAllByTestId("diff");
    expect(diffs).toHaveLength(1);
    expect(diffs[0].getAttribute("data-path")).toBe("src/app.ts");
  });

  it("reveals the diff after clicking Show diff", async () => {
    state.parsedFiles = [{ name: "hello.py", hunks: [hunk(LARGE_DIFF_THRESHOLD + 1)] }];
    state.changes = {
      data: { available: true, data: [file("hello.py", "modified")] },
      isLoading: false,
      error: null,
      isFetching: false,
    };
    renderChanges();
    await screen.findByText(/Large diff/);
    fireEvent.click(screen.getByRole("button", { name: "Show diff" }));
    expect(await screen.findByTestId("diff")).toHaveAttribute("data-path", "hello.py");
    expect(screen.queryByText(/Large diff/)).toBeNull();
  });
});

describe("derivePullRequestPanelState", () => {
  const ready: PullRequestInfo = {
    object: "session.github.info",
    available: true,
    gh_available: true,
    authenticated: true,
    branch: "feat/x",
    base_ref: "main",
    repo: { name_with_owner: "acme/app" },
    pr: {
      number: 1,
      title: "t",
      state: "OPEN",
      url: "u",
      is_draft: false,
      author: "a",
      base_ref: "main",
      head_ref: "feat/x",
      checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
    },
  };
  const q = (over: Partial<{ isLoading: boolean; error: unknown; data: PullRequestInfo }>) => ({
    isLoading: false,
    error: null as unknown,
    data: undefined as PullRequestInfo | undefined,
    ...over,
  });

  it("orders transient states ahead of data", () => {
    expect(derivePullRequestPanelState(q({ isLoading: true })).kind).toBe("loading");
    expect(derivePullRequestPanelState(q({ error: new RunnerOfflineError() })).kind).toBe(
      "runner-offline",
    );
    expect(derivePullRequestPanelState(q({ error: new Error("boom") })).kind).toBe("error");
  });

  it("reads an offline sandbox as sandbox-offline unless info was cached before it stopped", () => {
    const asleep = (over: Parameters<typeof q>[0]) => ({ ...q(over), sandboxAsleep: true });
    expect(derivePullRequestPanelState(asleep({ isLoading: true })).kind).toBe("sandbox-offline");
    expect(derivePullRequestPanelState(asleep({})).kind).toBe("sandbox-offline");
    expect(derivePullRequestPanelState(asleep({ data: ready })).kind).toBe("ready");
  });

  it("maps each unavailable reason to its own state", () => {
    expect(derivePullRequestPanelState(q({ data: undefined })).kind).toBe("unavailable");
    expect(
      derivePullRequestPanelState(
        q({ data: { object: "session.github.info", available: false, reason: "no_os_env" } }),
      ).kind,
    ).toBe("unavailable");
    expect(
      derivePullRequestPanelState(
        q({ data: { object: "session.github.info", available: false, reason: "not_a_git_repo" } }),
      ).kind,
    ).toBe("not-a-git-repo");
    expect(
      derivePullRequestPanelState(
        q({ data: { object: "session.github.info", available: false, reason: "host_outdated" } }),
      ).kind,
    ).toBe("host-outdated");
  });

  it("walks the gh layer: cli → auth → repo → pr → ready", () => {
    expect(derivePullRequestPanelState(q({ data: { ...ready, gh_available: false } }))).toEqual({
      kind: "no-cli",
      cli: "gh",
    });
    expect(derivePullRequestPanelState(q({ data: { ...ready, authenticated: false } })).kind).toBe(
      "repo-unresolved",
    );
    expect(derivePullRequestPanelState(q({ data: { ...ready, repo: null } })).kind).toBe(
      "repo-unresolved",
    );
    expect(
      derivePullRequestPanelState(
        q({ data: { ...ready, repo: null, pr: null, authenticated: false, reason: "no_remote" } }),
      ).kind,
    ).toBe("no-remote");
    // Installing the CLI can't help a checkout with no remote either.
    expect(
      derivePullRequestPanelState(
        q({
          data: {
            ...ready,
            gh_available: false,
            authenticated: false,
            repo: null,
            pr: null,
            reason: "no_remote",
          },
        }),
      ).kind,
    ).toBe("no-remote");
    const noPr = derivePullRequestPanelState(q({ data: { ...ready, pr: null } }));
    expect(noPr).toEqual({ kind: "no-pr", branch: "feat/x" });
    expect(derivePullRequestPanelState(q({ data: ready }))).toEqual({ kind: "ready" });
  });

  it("reads the remote host and the provider's auth from the payload", () => {
    expect(
      derivePullRequestPanelState(
        q({
          data: {
            object: "session.github.info",
            available: false,
            reason: "unsupported_remote",
            remote_host: "git.example.com",
          },
        }),
      ),
    ).toEqual({ kind: "unsupported-remote", remoteHost: "git.example.com" });
    // `auth` wins over the legacy fields, which still say gh is ready.
    const auth: PullRequestAuth = {
      authenticated: true,
      hint: null,
      cli: { name: "forge", available: true },
      accounts: null,
      selected_account: null,
    };
    const az = (over: Partial<PullRequestAuth>) => ({ ...ready, auth: { ...auth, ...over } });
    expect(derivePullRequestPanelState(q({ data: az({ authenticated: false }) })).kind).toBe(
      "repo-unresolved",
    );
    expect(derivePullRequestPanelState(q({ data: az({}) }))).toEqual({ kind: "ready" });
  });

  it("stops at a missing CLI only while signed out", () => {
    const azNoCli = (authenticated: boolean, over: Partial<PullRequestInfo> = {}) => ({
      ...ready,
      provider: "example_forge",
      provider_display: FORGE_DISPLAY,
      auth: {
        authenticated,
        hint: null,
        cli: { name: "forge", available: false },
        accounts: null,
        selected_account: null,
      },
      ...over,
    });
    expect(derivePullRequestPanelState(q({ data: azNoCli(false) }))).toEqual({
      kind: "no-cli",
      cli: "forge",
    });
    // A token signs in without the CLI, so the signed-in flow goes on as usual.
    expect(derivePullRequestPanelState(q({ data: azNoCli(true) }))).toEqual({ kind: "ready" });
    expect(derivePullRequestPanelState(q({ data: azNoCli(true, { pr: null }) }))).toEqual({
      kind: "no-pr",
      branch: "feat/x",
    });
    expect(derivePullRequestPanelState(q({ data: azNoCli(true, { repo: null }) })).kind).toBe(
      "repo-unresolved",
    );
  });
});

describe("session PR selection", () => {
  it.each([false, true])(
    "selects a previewed PR in a mounted panel (active: %s)",
    async (active) => {
      Object.assign(state.info!.data!, {
        tracking_available: true,
        prs: [
          {
            ...OTHER_PR,
            url: state.info!.data!.pr!.url,
            number: 6000,
          },
          OTHER_PR,
        ],
      });
      const { client, rerender } = renderPanel(false, active);
      expect(await screen.findByRole("list", { name: "Pull requests" })).toBeVisible();

      act(() => selectPullRequestInPanel(client, "conv_1", OTHER_PR.url));

      expect(await screen.findByRole("tab", { name: "Summary" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
      expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
        poll: active,
        prUrl: OTHER_PR.url,
      });

      rerender(<div />);
      selectPullRequestInPanel(client, "conv_1", state.info!.data!.pr!.url);
      rerender(<PullRequestPanel conversationId="conv_1" active={active} />);
      expect(screen.getByRole("tab", { name: "Summary" })).toHaveAttribute("aria-selected", "true");
      expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
        poll: active,
        prUrl: state.info!.data!.pr!.url,
      });
    },
  );

  it.each([false, true])("opens a single PR directly (stored list: %s)", async (stored) => {
    const url = state.info!.data!.pr!.url;
    const association: PullRequestAssociation = {
      url,
      host: "github.com",
      repository: "acme/app",
      number: 6000,
      relationship: "attached",
    };
    state.storesPrs = stored;
    Object.assign(state.info!.data!, {
      tracking_available: true,
      selected_pr_url: url,
      prs: [association],
    });
    if (stored) state.stored.conv_1 = [association];
    const { client, rerender } = renderPanel();

    expect(await screen.findByRole("tab", { name: "Summary" })).toBeVisible();
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Unlink PR" })).toBeEnabled();
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", { poll: true, prUrl: url });
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");

    Object.assign(state.info!.data!, { prs: [association, OTHER_PR] });
    if (stored) state.stored.conv_2 = [association, OTHER_PR];
    rerender(<PullRequestPanel conversationId="conv_2" />);
    expect(await screen.findByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();

    state.info!.data = { ...state.info!.data!, prs: [association] };
    if (stored) {
      act(() => {
        client.setQueryData(["session-pull-requests", "conv_2"], {
          prs: [association],
          synced: true,
        });
      });
    }
    rerender(<PullRequestPanel conversationId="conv_2" />);
    expect(await screen.findByRole("tab", { name: "Summary" })).toBeVisible();
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_2", { poll: true, prUrl: url });
  });

  it.each([
    ["ready", {}, true],
    ["draft", { is_draft: true }, false],
    ["blocked", { merge_state_status: "BLOCKED" }, false],
    ["conflicts", { merge_state_status: "DIRTY" }, false],
    ["behind", { merge_state_status: "BEHIND" }, false],
    ["hooks", { merge_state_status: "HAS_HOOKS" }, true],
    ["missing head", { head_sha: undefined }, false],
    ["unknown", { merge_state_status: "UNKNOWN" }, false],
    ["unsupported checks", { checks_supported: false }, true],
    ["merged", { state: "MERGED" }, false],
    [
      "auto merge",
      { auto_merge: { enabled_at: "today", enabled_by: "ada", merge_method: "SQUASH" } },
      false,
    ],
  ] as const)(
    "shows a compact merge action only when eligible: %s",
    (_name, overrides, expected) => {
      const pr = {
        ...state.info!.data!.pr!,
        checks: { total: 1, passing: 1, failing: 0, pending: 0, runs: [] },
        merge_state_status: "CLEAN",
        head_sha: "head",
        ...overrides,
      };
      Object.assign(state.info!.data!, {
        pr,
        capabilities: { merging: true },
        tracking_available: true,
        prs: [
          OTHER_PR,
          {
            url: pr.url,
            repository: "example/repo",
            host: "github.com",
            number: pr.number,
            relationship: "created",
          },
        ],
      });
      renderPanel();
      expect(!!screen.queryByRole("button", { name: "Merge" })).toBe(expected);
      expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    },
  );

  it("offers the PR's accounts to merge as from its compact row", () => {
    const pr = {
      ...state.info!.data!.pr!,
      checks: { total: 1, passing: 1, failing: 0, pending: 0, runs: [] },
      merge_state_status: "CLEAN",
      head_sha: "head",
    };
    Object.assign(state.info!.data!, {
      pr,
      capabilities: {
        account_switching: true,
        base_remote_selection: true,
        line_counts: true,
        linked_pr_diff: true,
        merging: true,
        merge_as_account: true,
      },
      accounts: ["work", "personal"].map((login) => ({
        login,
        active: login === "work",
        state: "success",
        host: "github.com",
      })),
      selected_account: "work",
      tracking_available: true,
      prs: [
        OTHER_PR,
        {
          url: pr.url,
          repository: "example/repo",
          host: "github.com",
          number: pr.number,
          relationship: "created",
        },
      ],
    });
    renderPanel();

    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Merge" }));
    expect(
      within(screen.getByRole("dialog")).getByRole("combobox", { name: "Merge as" }),
    ).toHaveTextContent("work (active)");
  });

  it.each(["failing", "pending", "cancelled", "skipped", "partial", "read-only"])(
    "keeps check details and uses mergeability for %s",
    async (reason) => {
      const pr = {
        ...state.info!.data!.pr!,
        merge_state_status: "UNSTABLE",
        head_sha: "head",
        checks: {
          total: 1,
          passing: 1,
          failing: 0,
          pending: 0,
          cancelled: 1,
          skipped: 2,
          runs: [{ name: "Build", bucket: "passing" as const, url: null }],
          ...(reason === "partial"
            ? { partial: true }
            : reason !== "read-only"
              ? { [reason]: 1 }
              : {}),
        },
      };
      state.canEdit = reason !== "read-only";
      Object.assign(state.info!.data!, {
        pr,
        capabilities: { merging: true },
        tracking_available: true,
        prs: [
          OTHER_PR,
          {
            url: pr.url,
            repository: "example/repo",
            host: "github.com",
            number: pr.number,
            relationship: "created",
          },
        ],
      });
      renderPanel();
      if (reason === "read-only") {
        const user = userEvent.setup();
        await user.click(screen.getByRole("button", { name: "Actions for example/repo #6000" }));
        expect(screen.queryByRole("menuitem", { name: "Unlink PR" })).toBeNull();
        expect(screen.getByRole("menuitem", { name: "Copy PR link" })).toBeEnabled();
        await user.keyboard("{Escape}");
      }

      expect(!!screen.queryByRole("button", { name: "Merge" })).toBe(reason !== "read-only");
      const list = within(screen.getByRole("list", { name: "Pull requests" }));
      expect(list.queryByRole("button", { name: /cancelled|skipped/ })).toBeNull();
      if (reason === "cancelled" || reason === "skipped") {
        expect(list.queryByRole("button", { name: "1 passed" })).toBeNull();
        return;
      }
      const passed = list.getByRole("button", { name: "1 passed" });
      expect(passed).toHaveTextContent(/^1$/);
      fireEvent.pointerEnter(passed);
      fireEvent.mouseOver(passed);
      expect(await screen.findByText("Build")).toBeVisible();
    },
  );

  it("opens rows and returns to the list while details load or fail", async () => {
    const user = userEvent.setup();
    const one = "https://github.com/example/one/pull/42";
    const two = "https://github.com/example/two/pull/42";
    state.info = {
      isLoading: false,
      error: null,
      isFetching: false,
      data: {
        ...state.info!.data!,
        object: "session.github.info",
        available: true,
        gh_available: true,
        authenticated: true,
        tracking_available: true,
        selected_pr_url: one,
        pr: { ...state.info!.data!.pr!, url: one, number: 42, title: "First repository" },
        prs: [
          {
            url: one,
            host: "github.com",
            repository: "example/one",
            number: 42,
            title: "First repository",
            relationship: "created",
          },
          {
            url: two,
            host: "github.com",
            repository: "example/two",
            number: 42,
            title: "Second repository",
            relationship: "created",
          },
        ],
      },
    };
    const { rerender } = renderPanel();
    await user.click(screen.getByRole("button", { name: "Actions for example/two #42" }));
    expect(screen.getByRole("menuitem", { name: "Open in GitHub" })).toHaveAttribute("href", two);
    await user.click(screen.getByRole("menuitem", { name: "Copy PR link" }));
    expect(await navigator.clipboard.readText()).toBe(two);
    await user.click(screen.getByRole("button", { name: "Actions for example/two #42" }));
    await user.click(screen.getByRole("menuitem", { name: "Unlink PR" }));
    expect(state.unlink.mutate).toHaveBeenCalledWith(two, expect.any(Object));

    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "example/two #42 — Second repository" }));
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: two,
    });
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    expect(screen.getByRole("button", { name: "All pull requests (2)" })).toBeVisible();

    state.info = { isLoading: true, error: null, isFetching: true };
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByText("Loading pull requests…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Link a PR" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Unlink PR" })).toBeEnabled();

    state.info = { isLoading: false, error: new Error("Metadata unavailable"), isFetching: false };
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByRole("link", { name: "Open the PR on GitHub" })).toHaveAttribute(
      "href",
      two,
    );
    await user.click(screen.getByRole("button", { name: "All pull requests (2)" }));
    expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "example/one #42 — First repository" }));
    expect(usePullRequestInfo).toHaveBeenLastCalledWith("conv_1", {
      poll: true,
      prUrl: one,
    });

    state.info = { isLoading: true, error: null, isFetching: true };
    rerender(<PullRequestPanel conversationId="conv_other" />);
    expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
  });

  it("filters the list by each PR's live or last-known status", async () => {
    const user = userEvent.setup();
    const base = state.info!.data!;
    const association = (number: number, title: string, extra = {}) => ({
      url: `https://github.com/example/repo/pull/${number}`,
      host: "github.com",
      repository: "example/repo",
      number,
      title,
      relationship: "attached" as const,
      ...extra,
    });
    const liveInfo = (number: number, title: string, prState: string, isDraft: boolean) => ({
      isLoading: false,
      error: null,
      data: {
        ...base,
        pr: {
          ...base.pr!,
          url: `https://github.com/example/repo/pull/${number}`,
          number,
          title,
          state: prState,
          is_draft: isDraft,
        },
      },
    });
    // Live details override a stale stored state; without them the stored state applies.
    const prs = [
      association(1, "Open work", { state: "OPEN" }),
      association(2, "Draft work", { state: "OPEN", is_draft: false }),
      association(3, "Shipped work", { state: "MERGED" }),
      association(4, "Abandoned work", { state: "OPEN" }),
      association(5, "Unchecked work"),
    ];
    state.infoByUrl = {
      [prs[0].url]: liveInfo(1, "Open work", "OPEN", false),
      [prs[1].url]: liveInfo(2, "Draft work", "OPEN", true),
      [prs[3].url]: liveInfo(4, "Abandoned work", "CLOSED", false),
    };
    Object.assign(base, { tracking_available: true, selected_pr_url: prs[0].url, prs });
    const { rerender } = renderPanel();
    const list = () => screen.getByRole("list", { name: "Pull requests" });
    const rowNames = () =>
      within(list())
        .getAllByRole("button", { name: /^example\/repo #\d+ — / })
        .map((row) => row.getAttribute("aria-label"));

    await user.click(screen.getByRole("button", { name: "Filter pull requests by status" }));
    const counts = screen.getAllByRole("menuitemradio").map((option) => option.textContent);
    expect(counts).toEqual(["All 5", "Open 1", "Draft 1", "Merged 1", "Closed 1"]);
    expect(screen.getByRole("menuitemradio", { name: "All 5" })).toBeChecked();
    await user.click(screen.getByRole("menuitemradio", { name: /^Closed/ }));
    expect(rowNames()).toEqual(["example/repo #4 — Abandoned work"]);

    // The filter survives opening a PR and returning to the list.
    await user.click(screen.getByRole("button", { name: "example/repo #4 — Abandoned work" }));
    expect(screen.queryByRole("button", { name: /Filter pull requests/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "All pull requests (5)" }));
    expect(rowNames()).toEqual(["example/repo #4 — Abandoned work"]);

    await user.click(screen.getByRole("button", { name: "Filter pull requests: Closed" }));
    await user.click(screen.getByRole("menuitemradio", { name: /^Draft/ }));
    expect(rowNames()).toEqual(["example/repo #2 — Draft work"]);

    // A draft marked ready leaves the Draft filter on its next poll.
    state.infoByUrl[prs[1].url] = liveInfo(2, "Draft work", "OPEN", false);
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("No draft pull requests");
    await user.click(screen.getByRole("button", { name: "Show all pull requests" }));
    expect(rowNames()).toHaveLength(5);
    expect(screen.getByRole("button", { name: "Filter pull requests by status" })).toBeVisible();
  });

  it("ignores a remembered filter once a tab's list has one PR left", async () => {
    const user = userEvent.setup();
    const pr = (number: number, prState: string) => ({
      url: `https://github.com/example/repo/pull/${number}`,
      host: "github.com",
      repository: "example/repo",
      number,
      relationship: "attached" as const,
      state: prState,
    });
    const data = state.info!.data!;
    data.tracking_available = true;
    data.prs = [pr(1, "OPEN"), pr(2, "MERGED")];
    const { rerender } = renderPanel();
    await user.click(screen.getByRole("button", { name: "Filter pull requests by status" }));
    await user.click(screen.getByRole("menuitemradio", { name: /^Merged/ }));
    expect(screen.queryByRole("button", { name: "example/repo #1" })).toBeNull();

    state.info = { ...state.info!, data: { ...data, prs: [pr(1, "OPEN")] } };
    rerender(<PullRequestPanel conversationId="conv_1" onOpenPullRequest={vi.fn()} />);
    expect(screen.getByRole("button", { name: "example/repo #1" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /Filter pull requests/ })).toBeNull();
  });

  describe("row fields", () => {
    const FIELDS_KEY = "omnigent:pull-request-panel-fields";
    const longUrl =
      "https://github.enterprise.example.com/acme/an-extremely-long-repository-name/pull/12345";
    const longLabel =
      "github.enterprise.example.com/acme/an-extremely-long-repository-name #12345 — Fix the thing";
    const linkPrs = (prs: PullRequestAssociation[] = [OTHER_PR]) => {
      const base = state.info!.data!;
      const longPr: PullRequestAssociation = {
        url: longUrl,
        host: "github.enterprise.example.com",
        repository: "acme/an-extremely-long-repository-name",
        number: 12345,
        title: "Fix the thing",
        relationship: "attached",
      };
      state.infoByUrl = {
        [longUrl]: {
          isLoading: false,
          error: null,
          data: {
            ...base,
            pr: {
              ...base.pr!,
              url: longUrl,
              number: 12345,
              title: "Fix the thing",
              state: "MERGED",
            },
          },
        },
      };
      Object.assign(base, {
        tracking_available: true,
        selected_pr_url: longUrl,
        prs: [longPr, ...prs],
      });
    };
    const longRow = () => screen.getByRole("button", { name: longLabel });

    it("shows the title before the number and hides the repository, keeping the full label", () => {
      linkPrs();
      renderPanel();
      expect(longRow()).toHaveTextContent(/^Fix the thing #12345$/);
      expect(longRow()).toHaveAttribute("title", longLabel);
      expect(screen.getByLabelText("Pull request status: Merged")).toBeVisible();
    });

    it("toggles fields from the menu and remembers them after a remount", async () => {
      const user = userEvent.setup();
      linkPrs();
      const { unmount } = renderPanel();
      await user.click(screen.getByRole("button", { name: "Show fields" }));
      await user.click(screen.getByRole("menuitemcheckbox", { name: "Repository" }));
      // The menu stays open for the next toggle.
      await user.click(screen.getByRole("menuitemcheckbox", { name: "Status" }));
      await user.click(screen.getByRole("menuitemcheckbox", { name: "Number" }));
      await user.keyboard("{Escape}");
      expect(longRow()).toHaveTextContent(
        /^Fix the thing github\.enterprise\.example\.com\/acme\/an-extremely-long-repository-name$/,
      );
      expect(screen.queryByLabelText("Pull request status: Merged")).toBeNull();

      unmount();
      renderPanel();
      expect(longRow()).toHaveTextContent(
        /^Fix the thing github\.enterprise\.example\.com\/acme\/an-extremely-long-repository-name$/,
      );
      expect(screen.queryByLabelText("Pull request status: Merged")).toBeNull();
      await user.click(screen.getByRole("button", { name: "Show fields" }));
      expect(screen.getByRole("menuitemcheckbox", { name: "Repository" })).toBeChecked();
      expect(screen.getByRole("menuitemcheckbox", { name: "Status" })).not.toBeChecked();
      expect(screen.getByRole("menuitemcheckbox", { name: "Number" })).not.toBeChecked();
    });

    it.each([
      ["corrupt JSON", "{not json", /^Fix the thing #12345$/],
      // Bad values fall back per field; names a later version dropped are ignored.
      [
        "unknown fields and values",
        JSON.stringify({ repository: true, number: null, avatar: true }),
        /^Fix the thing github\.enterprise\.example\.com\/acme\/an-extremely-long-repository-name #12345$/,
      ],
    ])("falls back to the default fields for %s", (_case, stored, text) => {
      window.localStorage.setItem(FIELDS_KEY, stored);
      linkPrs();
      renderPanel();
      expect(longRow()).toHaveTextContent(text);
      expect(screen.getByLabelText("Pull request status: Merged")).toBeVisible();
    });

    it("keeps the title, or the identity of an untitled PR, with every field hidden", async () => {
      const user = userEvent.setup();
      window.localStorage.setItem(
        FIELDS_KEY,
        JSON.stringify({ number: false, repository: false, status: false }),
      );
      linkPrs([]);
      // A single PR has nothing to filter, but its fields can still be chosen.
      const { rerender } = renderPanel(false, undefined, vi.fn());
      expect(screen.queryByRole("button", { name: /Filter pull requests/ })).toBeNull();
      expect(longRow()).toHaveTextContent(/^Fix the thing$/);
      await user.click(screen.getByRole("button", { name: "Show fields" }));
      const title = screen.getByRole("menuitemcheckbox", { name: "Title" });
      expect(title).toBeChecked();
      expect(title).toHaveAttribute("aria-disabled", "true");
      await user.click(title);
      await user.keyboard("{Escape}");
      expect(longRow()).toHaveTextContent(/^Fix the thing$/);

      state.info!.data!.prs = [{ ...state.info!.data!.prs![0], title: null }];
      state.infoByUrl = {};
      rerender(<PullRequestPanel conversationId="conv_1" onOpenPullRequest={vi.fn()} />);
      const untitled =
        "github.enterprise.example.com/acme/an-extremely-long-repository-name #12345";
      expect(screen.getByRole("button", { name: untitled })).toHaveTextContent(untitled);
    });

    it("keeps the menu's tooltip closed when focus returns after the menu closes", async () => {
      const user = userEvent.setup();
      linkPrs();
      renderPanel();
      const trigger = screen.getByRole("button", { name: "Show fields" });
      await user.hover(trigger);
      expect(await screen.findByRole("tooltip")).toHaveTextContent("Show fields");
      await user.click(trigger);
      await user.keyboard("{Escape}");
      expect(trigger).toHaveFocus();
      expect(screen.queryByRole("tooltip")).toBeNull();
    });

    it("keeps the from-branch marker with the number hidden", () => {
      window.localStorage.setItem(FIELDS_KEY, JSON.stringify({ number: false }));
      const url = "https://github.com/example/one/pull/42";
      Object.assign(state.info!.data!, {
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          OTHER_PR,
          {
            url,
            host: "github.com",
            repository: "example/one",
            number: 42,
            title: "Branch work",
            relationship: "inferred",
          },
        ],
      });
      renderPanel();
      expect(
        screen.getByRole("button", { name: "example/one #42 (from branch) — Branch work" }),
      ).toHaveTextContent(/^Branch work \(from branch\)$/);
    });

    it("keeps the merge action and the Host offline note with Status hidden", () => {
      window.localStorage.setItem(FIELDS_KEY, JSON.stringify({ status: false }));
      const pr = {
        ...state.info!.data!.pr!,
        checks: { total: 1, passing: 1, failing: 0, pending: 0, runs: [] },
        merge_state_status: "CLEAN",
        head_sha: "head",
      };
      Object.assign(state.info!.data!, {
        pr,
        capabilities: { merging: true },
        tracking_available: true,
        prs: [
          OTHER_PR,
          {
            url: pr.url,
            repository: "example/repo",
            host: "github.com",
            number: pr.number,
            title: "Ready work",
            state: "OPEN",
            relationship: "created",
          },
        ],
      });
      const { rerender } = renderPanel();
      expect(screen.getByRole("button", { name: "Merge" })).toBeVisible();

      state.info = { ...state.info!, error: new RunnerOfflineError() };
      rerender(<PullRequestPanel conversationId="conv_1" />);
      const list = screen.getByRole("list", { name: "Pull requests" });
      expect(within(list).getAllByText("Host offline")).toHaveLength(2);
      expect(within(list).queryByLabelText("Pull request status: Open")).toBeNull();
    });
  });

  it("shows the server's stored PRs and lets them be unlinked while the host is offline", async () => {
    const user = userEvent.setup();
    const one = "https://github.com/example/one/pull/42";
    const two = "https://github.com/example/two/pull/7";
    const checkedAt = Date.UTC(2026, 9, 22, 17, 30) / 1000;
    state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
    state.stored.conv_1 = [
      {
        url: one,
        host: "github.com",
        repository: "example/one",
        number: 42,
        title: "Ship it",
        relationship: "created",
        state: "MERGED",
        is_draft: false,
        state_checked_at: checkedAt,
      },
      {
        url: two,
        host: "github.com",
        repository: "example/two",
        number: 7,
        title: null,
        relationship: "inferred",
      },
    ];
    const { client } = renderPanel();

    const list = await screen.findByRole("list", { name: "Pull requests" });
    expect(within(list).getByLabelText("Pull request status: Merged")).toBeVisible();
    expect(within(list).getAllByText("Host offline")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Merge" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Actions for example/one #42" }));
    expect(screen.getByRole("menuitem", { name: "Open in GitHub" })).toHaveAttribute("href", one);
    await user.click(screen.getByRole("menuitem", { name: "Copy PR link" }));
    expect(await navigator.clipboard.readText()).toBe(one);
    await user.click(screen.getByRole("button", { name: "example/one #42 — Ship it" }));
    const stored = screen.getByTestId("github-stored-pr");
    expect(within(stored).getByRole("link", { name: /Ship it/ })).toHaveAttribute("href", one);
    expect(within(stored).getByLabelText("Pull request status: Merged")).toBeInTheDocument();
    expect(within(stored).getByRole("status")).toHaveTextContent(
      `Last sync time: ${new Date(checkedAt * 1000).toLocaleString()}. To load the PR details, please reconnect the session’s host.`,
    );
    // Linking verifies the PR with the host's account; unlinking is the server's.
    expect(
      screen.getByRole("button", { name: "Link a PR (needs the host online)" }),
    ).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Unlink PR" }));
    expect(state.unlink.mutate).toHaveBeenCalledWith(one, expect.anything());
    const [, { onSuccess }] = state.unlink.mutate.mock.calls[0];
    act(() => {
      const remaining = { prs: state.stored.conv_1.slice(1), synced: true };
      client.setQueryData(["session-pull-requests", "conv_1"], remaining);
      onSuccess(remaining);
    });
    // A PR the host never fetched has no sync time to show.
    expect(within(screen.getByTestId("github-stored-pr")).getByRole("status")).toHaveTextContent(
      /^To load the PR details, please reconnect the session’s host\.$/,
    );
    expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Unlink PR" }));
    expect(state.unlink.mutate).toHaveBeenLastCalledWith(two, expect.any(Object));
    const [, callbacks] = state.unlink.mutate.mock.calls[1];
    act(() => {
      client.setQueryData(["session-pull-requests", "conv_1"], { prs: [], synced: true });
      callbacks.onSuccess({ prs: [] });
    });
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
    expect(screen.queryByTestId("github-stored-pr")).toBeNull();
  });

  it("selects the merged and closed PRs and unlinks them together", async () => {
    const user = userEvent.setup();
    const pr = (number: number, prState: string): PullRequestAssociation => ({
      url: `https://github.com/example/app/pull/${number}`,
      host: "github.com",
      repository: "example/app",
      number,
      title: `Change ${number}`,
      relationship: "created",
      state: prState,
    });
    const [merged, open, closed] = [pr(1, "MERGED"), pr(2, "OPEN"), pr(3, "CLOSED")];
    state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
    state.stored.conv_1 = [merged, open, closed];
    renderPanel();
    await screen.findByRole("list", { name: "Pull requests" });

    await user.click(screen.getByRole("button", { name: "Select PRs to unlink" }));
    const toolbar = screen.getByRole("toolbar", { name: "Unlink pull requests" });
    expect(within(toolbar).getByRole("button", { name: /Unlink 0/ })).toBeDisabled();
    await user.click(within(toolbar).getByRole("button", { name: "Merged & closed" }));
    expect(screen.getByRole("checkbox", { name: "Select example/app #1" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select example/app #2" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select example/app #3" })).toBeChecked();
    // In selection mode a row click toggles it rather than opening the PR.
    await user.click(screen.getByRole("button", { name: "example/app #2 — Change 2" }));
    expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select all pull requests" })).toBeChecked();
    await user.click(screen.getByRole("checkbox", { name: "Select example/app #2" }));
    // A status filter limits the bulk unlink to the rows it shows.
    await user.click(screen.getByRole("button", { name: "Filter pull requests by status" }));
    await user.click(screen.getByRole("menuitemradio", { name: /^Merged/ }));
    expect(toolbar).toHaveTextContent("1 selected");
    expect(within(toolbar).getByRole("button", { name: /Unlink 1/ })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Filter pull requests: Merged" }));
    await user.click(screen.getByRole("menuitemradio", { name: /^All/ }));

    await user.click(within(toolbar).getByRole("button", { name: /Unlink 2/ }));
    expect(state.unlink.mutate).toHaveBeenCalledWith([merged.url, closed.url], expect.any(Object));
    const [, { onSuccess }] = state.unlink.mutate.mock.calls[0];
    act(() => onSuccess({ prs: [open] }));
    expect(screen.queryByRole("toolbar", { name: "Unlink pull requests" })).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("offers bulk unlink only to editors", async () => {
    state.canEdit = false;
    state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
    state.stored.conv_1 = [OTHER_PR, { ...OTHER_PR, url: `${OTHER_PR.url}0`, number: 60010 }];
    renderPanel();
    await screen.findByRole("list", { name: "Pull requests" });
    expect(screen.queryByRole("button", { name: "Select PRs to unlink" })).toBeNull();
  });

  it.each([
    { reason: "error", prCount: 2 },
    { reason: "health", prCount: 2 },
    { reason: "sandbox", prCount: 2 },
    { reason: "health", prCount: 1 },
  ])(
    "replaces cached checks/merge with stored metadata and recovers: $reason ($prCount PRs)",
    async ({ reason, prCount }) => {
      const user = userEvent.setup();
      const url = "https://github.com/acme/app/pull/6000";
      const attached: PullRequestAssociation = {
        url,
        host: "github.com",
        repository: "acme/app",
        number: 6000,
        title: "Attached while online",
        relationship: "attached",
        state: "OPEN",
        is_draft: false,
        state_checked_at: Date.now() / 1000 - 60,
      };
      const prs = prCount === 1 ? [attached] : [attached, OTHER_PR];
      Object.assign(state.info!.data!, {
        tracking_available: true,
        selected_pr_url: url,
        prs,
        capabilities: { merging: true },
        pr: {
          ...state.info!.data!.pr!,
          url,
          title: "Live title",
          merge_state_status: "UNSTABLE",
          head_sha: "head",
        },
      });
      state.stored.conv_1 = prs;
      const { rerender } = renderPanel();
      if (prCount === 1) {
        await screen.findByRole("tab", { name: "Summary" });
        expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
      } else {
        await screen.findByRole("list", { name: "Pull requests" });
        expect(screen.getByRole("button", { name: "Merge" })).toBeEnabled();
      }
      expect(screen.getByRole("region", { name: "Merge" })).toBeVisible();
      expect(screen.getByRole("button", { name: "66 passed" })).toBeVisible();
      const online = state.info!;
      expect(screen.queryByTestId("github-stored-pr")).toBeNull();

      // React Query keeps the last payload when the refetch fails.
      state.info = { ...state.info!, error: reason === "error" ? new RunnerOfflineError() : null };
      state.serveable = reason === "health" ? false : undefined;
      state.sandboxAsleep = reason === "sandbox";
      rerender(<PullRequestPanel conversationId="conv_1" />);

      expect(screen.queryByRole("region", { name: "Merge" })).toBeNull();
      expect(screen.queryByRole("button", { name: "66 passed" })).toBeNull();
      if (prCount > 1) {
        const status = screen.getAllByText(
          reason === "sandbox" ? "Sandbox asleep" : "Host offline",
        )[0];
        await user.hover(status);
        expect(await screen.findByRole("tooltip")).toHaveTextContent("Last sync time:");
        await user.unhover(status);
        await user.click(
          screen.getByRole("button", { name: "acme/app #6000 — Attached while online" }),
        );
      } else {
        expect(screen.getByRole("heading", { name: "Pull Requests" })).toBeVisible();
        expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
      }
      const stored = screen.getByTestId("github-stored-pr");
      expect(within(stored).getByRole("status")).toHaveTextContent("Last sync time:");
      expect(within(stored).getByRole("link", { name: /Attached while online/ })).toHaveAttribute(
        "href",
        url,
      );
      expect(within(stored).getByLabelText("Pull request status: Open")).toBeInTheDocument();
      expect(screen.queryByText(/The agent is asleep/)).toBeNull();
      expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
      state.info = online;
      state.serveable = true;
      state.sandboxAsleep = false;
      rerender(<PullRequestPanel conversationId="conv_1" />);
      expect(screen.getByRole("tab", { name: "Summary" })).toBeVisible();
      if (prCount > 1) {
        await user.click(screen.getByRole("button", { name: "All pull requests (2)" }));
        expect(screen.getByRole("button", { name: "Merge" })).toBeEnabled();
      } else {
        expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
        expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
      }
      expect(screen.getByRole("region", { name: "Merge" })).toBeVisible();
      expect(screen.getByRole("button", { name: "66 passed" })).toBeVisible();
      expect(screen.queryByTestId("github-stored-pr")).toBeNull();
      expect(screen.queryByText("Host offline")).toBeNull();
    },
  );

  it.each([true, false])(
    "treats an empty server list as authoritative (offline: %s)",
    async (offline) => {
      const url = "https://github.com/acme/app/pull/6000";
      const cached: PullRequestAssociation = {
        url,
        host: "github.com",
        repository: "acme/app",
        number: 6000,
        title: "Unlinked in another tab",
        relationship: "attached",
      };
      Object.assign(state.info!.data!, {
        tracking_available: true,
        selected_pr_url: url,
        prs: [cached],
      });
      state.info = { ...state.info!, error: offline ? new RunnerOfflineError() : null };
      state.stored.conv_1 = [cached];
      const { client } = renderPanel();
      await screen.findByRole("button", { name: "Unlink PR" });
      expect(screen.queryByRole("button", { name: /All pull requests/ })).toBeNull();
      act(() => {
        client.setQueryData(["session-pull-requests", "conv_1"], { prs: [], synced: true });
      });

      await waitFor(() => expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull());
      expect(screen.queryByTestId("github-stored-pr")).toBeNull();
      expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    },
  );

  it("disables an open link form when the host disconnects", async () => {
    const user = userEvent.setup();
    Object.assign(state.info!.data!, {
      tracking_available: true,
      prs: [
        {
          url: "https://github.com/acme/app/pull/6000",
          host: "github.com",
          repository: "acme/app",
          number: 6000,
          relationship: "attached",
        },
      ],
    });
    const { rerender } = renderPanel();
    await user.click(await screen.findByRole("button", { name: "Link a PR" }));
    await user.type(
      screen.getByRole("textbox", { name: "Pull request URL" }),
      "https://github.com/acme/app/pull/7",
    );
    state.serveable = false;
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByRole("textbox", { name: "Pull request URL" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Link" })).toBeDisabled();
    state.serveable = true;
    rerender(<PullRequestPanel conversationId="conv_1" />);
    expect(screen.getByRole("button", { name: "Link" })).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Pull request URL" })).toHaveValue(
      "https://github.com/acme/app/pull/7",
    );
  });

  it.each([
    {
      offline: "the host is disconnected",
      serveable: false,
      sandboxAsleep: false,
      message: "To link a PR, please reconnect the session’s host.",
    },
    {
      offline: "the sandbox is asleep",
      serveable: undefined,
      sandboxAsleep: true,
      message: "To link a PR, send a message to start the session’s sandbox.",
    },
  ])(
    "asks for the host instead of offering to link a PR while $offline",
    async ({ serveable, sandboxAsleep, message }) => {
      state.serveable = serveable;
      state.sandboxAsleep = sandboxAsleep;
      // Cached from before the host went away, as after unlinking the last PR offline.
      Object.assign(state.info!.data!, {
        tracking_available: true,
        prs: [],
        pr: null,
        selected_pr_url: undefined,
      });
      state.stored.conv_1 = [];
      renderPanel();

      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(screen.getByText("No PR linked to this session")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Link a PR/ })).toBeNull();
    },
  );

  it("still offers to link a PR on an older server while the host is disconnected", () => {
    state.storesPrs = false;
    state.serveable = false;
    Object.assign(state.info!.data!, {
      tracking_available: true,
      prs: [],
      pr: null,
      selected_pr_url: undefined,
    });
    renderPanel();

    expect(screen.getByRole("button", { name: "Link a PR" })).toBeEnabled();
  });

  it("says when the server hasn't imported the session's PRs yet", async () => {
    state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
    state.stored.conv_1 = [];
    state.unsynced.add("conv_1");
    renderPanel();

    expect(
      await screen.findByText(
        "This session’s PRs haven’t synced to the server yet. To load them, please reconnect the session’s host.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps an older server's offline panel as it was", () => {
    state.storesPrs = false;
    Object.assign(state.info!.data!, {
      tracking_available: true,
      selected_pr_url: "https://github.com/acme/app/pull/6000",
      prs: [
        {
          url: "https://github.com/acme/app/pull/6000",
          host: "github.com",
          repository: "acme/app",
          number: 6000,
          title: "Live only",
          relationship: "attached",
        },
      ],
    });
    state.info = { ...state.info!, error: new RunnerOfflineError() };
    renderPanel();

    expect(screen.queryByTestId("github-stored-pr")).toBeNull();
    expect(screen.getByRole("button", { name: "Link a PR" })).toBeEnabled();
  });

  it.each(["javascript:alert(1)", "http://github.com/acme/app/pull/1"])(
    "links a stored PR only over https and marks a draft: %s",
    async (url) => {
      state.info = { isLoading: false, error: new RunnerOfflineError(), isFetching: false };
      state.stored.conv_1 = [
        {
          url,
          host: "github.com",
          repository: "acme/app",
          number: 1,
          title: "Not a link",
          relationship: "created",
          state: "OPEN",
          is_draft: true,
        },
      ];
      renderPanel();

      // The details remount once the selection settles on the stored PR.
      await waitFor(() =>
        expect(
          within(screen.getByTestId("github-stored-pr")).getByLabelText(
            "Pull request status: Draft",
          ),
        ).toBeInTheDocument(),
      );
      const stored = screen.getByTestId("github-stored-pr");
      expect(within(stored).queryByRole("link")).toBeNull();
      expect(within(stored).getByText("Not a link")).toBeInTheDocument();
    },
  );

  it("asks to start a sleeping sandbox rather than reconnect a host", async () => {
    const url = "https://github.com/acme/app/pull/6000";
    state.sandboxAsleep = true;
    state.info = { isLoading: false, error: null, isFetching: false };
    state.stored.conv_1 = [
      {
        url,
        host: "github.com",
        repository: "acme/app",
        number: 6000,
        title: "Sandbox PR",
        relationship: "created",
        state: "OPEN",
        is_draft: false,
        state_checked_at: null,
      },
    ];
    renderPanel();

    return waitFor(() =>
      expect(within(screen.getByTestId("github-stored-pr")).getByRole("status")).toHaveTextContent(
        /^To load the PR details, send a message to start the session’s sandbox\.$/,
      ),
    );
  });

  it("says the sandbox is starting while it wakes", async () => {
    const url = "https://github.com/acme/app/pull/6001";
    state.sandboxAsleep = true;
    sandboxStarting = true;
    try {
      state.info = { isLoading: false, error: null, isFetching: false };
      state.stored.conv_1 = [
        {
          url,
          host: "github.com",
          repository: "acme/app",
          number: 6001,
          title: "Waking PR",
          relationship: "created",
          state: "OPEN",
          is_draft: false,
          state_checked_at: null,
        },
      ];
      renderPanel();
      await waitFor(() =>
        expect(
          within(screen.getByTestId("github-stored-pr")).getByRole("status"),
        ).toHaveTextContent(/^Starting the session’s sandbox\. The PR details will load/),
      );
    } finally {
      sandboxStarting = false;
    }
  });

  it.each([undefined, null, "", "   "])(
    "falls back to the PR identity when its title is %j",
    (title) => {
      const url = "https://github.com/example/one/pull/42";
      Object.assign(state.info!.data!, {
        tracking_available: true,
        selected_pr_url: url,
        prs: [
          OTHER_PR,
          {
            url,
            host: "github.com",
            repository: "example/one",
            number: 42,
            title,
            relationship: "created",
          },
        ],
      });
      renderPanel();
      const picker = screen.getByRole("list", { name: "Pull requests" });
      expect(screen.getByRole("button", { name: "example/one #42" })).toHaveTextContent(
        /^example\/one #42$/,
      );
      expect(picker).not.toHaveAttribute("title");
      expect(screen.getByRole("button", { name: "example/one #42" })).toBeVisible();
    },
  );

  it("keeps the host and inferred marker alongside a trimmed PR title", () => {
    const url = "https://github.example.com/example/one/pull/42";
    Object.assign(state.info!.data!, {
      tracking_available: true,
      selected_pr_url: url,
      prs: [
        OTHER_PR,
        {
          url,
          host: "github.example.com",
          repository: "example/one",
          number: 42,
          title: "  Fix session selection  ",
          relationship: "inferred",
        },
      ],
    });
    renderPanel();
    const picker = screen.getByRole("list", { name: "Pull requests" });
    const label = "github.example.com/example/one #42 (from branch) — Fix session selection";
    expect(picker).toHaveTextContent("Fix session selection #42 (from branch)");
    expect(picker).not.toHaveAttribute("title");
    expect(screen.getByRole("button", { name: label })).toBeVisible();
  });

  it("passes the selected PR and revisions into file queries", () => {
    const url = "https://github.com/example/two/pull/42";
    state.info = {
      isLoading: false,
      error: null,
      isFetching: false,
      data: {
        object: "session.github.info",
        available: true,
        gh_available: true,
        authenticated: true,
        selected_pr_url: url,
        pr: {
          number: 42,
          title: "Second repo",
          url,
          state: "OPEN",
          is_draft: false,
          author: "user",
          head_ref: "topic",
          base_ref: "main",
          head_sha: "head",
          base_sha: "base",
          checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
        },
      },
    };
    renderPanel();
    expect(usePullRequestChangedFiles).toHaveBeenLastCalledWith("conv_1", true, url, "base:head");
  });
});

it.each([
  [true, true, true],
  [false, true, false],
  [true, false, false],
  [true, undefined, false],
])(
  "gates comment posting on edit access %s and host capability %s",
  (canEdit, capability, visible) => {
    state.canEdit = canEdit;
    state.info!.data!.selected_pr_url = state.info!.data!.pr!.url;
    state.info!.data!.capabilities = {
      account_switching: false,
      base_remote_selection: false,
      line_counts: false,
      linked_pr_diff: false,
      comment_posting: capability,
    };
    renderComments();
    expect(screen.queryByRole("textbox", { name: "New PR comment" }) !== null).toBe(visible);
  },
);

it.each(["capabilities", "selected_pr_url"] as const)(
  "hides comment posting without %s",
  (missing) => {
    state.info!.data!.selected_pr_url = state.info!.data!.pr!.url;
    state.info!.data!.capabilities = {
      account_switching: false,
      base_remote_selection: false,
      line_counts: false,
      linked_pr_diff: false,
      comment_posting: true,
    };
    if (missing === "capabilities") delete state.info!.data!.capabilities;
    else delete state.info!.data!.selected_pr_url;
    renderComments();
    expect(screen.queryByRole("textbox", { name: "New PR comment" })).toBeNull();
    expect(screen.getByText("No comments yet.").parentElement).toHaveClass("pb-16");
  },
);

it("saves a local comment as agent context and retains earlier revisions", async () => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
  const diffs = await vi.importActual<typeof DiffsModule>("@pierre/diffs");
  state.parsedFiles = diffs.parsePatchFiles(
    "diff --git a/hello.py b/hello.py\n--- a/hello.py\n+++ b/hello.py\n@@ -1 +1 @@\n-old\n+new\n",
  )[0]!.files;
  state.changes!.data!.data = [file("hello.py", "modified")];
  state.diff = {
    object: "session.github.pr_diff",
    patch: "PATCH",
    head_sha: "a".repeat(40),
    base_sha: "b".repeat(40),
  };
  const comments: Comment[] = [];
  const requests: string[] = [];
  let failMutation = false;
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    requests.push(`${init?.method ?? "GET"} ${url}`);
    if (failMutation && (init?.method === "PATCH" || init?.method === "DELETE"))
      return new Response(null, { status: 500, statusText: "Try again" });
    if (url.endsWith("/comments") && init?.method === "POST") {
      const comment = {
        ...JSON.parse(String(init.body)),
        id: "local-1",
        conversation_id: "conv_1",
        status: "draft",
        created_by: null,
        created_at: 0,
        updated_at: 1,
        anchor_content: null,
      } as Comment;
      comments.push(comment);
      return new Response(JSON.stringify(comment));
    }
    if (url.endsWith("/comments/local-1") && init?.method === "PATCH") {
      Object.assign(comments[0]!, JSON.parse(String(init.body)));
      return new Response(JSON.stringify(comments[0]));
    }
    if (url.endsWith("/comments/local-1") && init?.method === "DELETE") {
      comments.splice(0);
      return new Response(null, { status: 204 });
    }
    return new Response(JSON.stringify(comments));
  });
  onTestFinished(() => {
    fetch.mockRestore();
    clearLocalReviewContexts("conv_1");
  });
  const { client } = renderChanges();
  const contexts = renderHook(() => usePendingLocalReviewContexts("conv_1"));
  await userEvent.click(screen.getByRole("button", { name: "Start a new review conversation" }));
  expect(
    within(screen.getByRole("group", { name: "Comment destination" }))
      .getAllByRole("button")
      .map((button) => button.textContent),
  ).toEqual(["GitHub", "Agent"]);
  expect(screen.getByRole("button", { name: "Agent" })).toHaveAttribute("aria-pressed", "true");
  await userEvent.hover(screen.getByRole("button", { name: "Agent" }));
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Leave a comment for your agent in this session.",
  );
  await userEvent.unhover(screen.getByRole("button", { name: "Agent" }));
  await userEvent.type(
    screen.getByRole("textbox", { name: "New review comment" }),
    "Handle empty input",
  );
  fireEvent.keyDown(screen.getByRole("textbox", { name: "New review comment" }), {
    key: "Enter",
    metaKey: true,
  });
  await screen.findByRole("region", { name: "Local review comment" });
  expect(comments[0]?.anchor_metadata).toMatchObject({
    side: "RIGHT",
    line: 1,
    head_sha: "a".repeat(40),
  });
  expect(requests.filter((request) => request.startsWith("POST"))).toEqual([
    "POST /v1/sessions/conv_1/comments",
  ]);
  expect(contexts.result.current).toHaveLength(1);
  expect(contexts.result.current[0]).toMatchObject({ id: "local-1", body: "Handle empty input" });
  expect(requests.some((request) => request.includes("/comments/send"))).toBe(false);
  const other = {
    ...comments[0]!,
    id: "other",
    body: "Feedback on a different PR",
    anchor_metadata: { ...comments[0]!.anchor_metadata!, pr_url: "https://example.com/pr/other" },
  };
  const addressed = { ...comments[0]!, id: "addressed", status: "addressed" as const };
  await act(async () => {
    client.setQueryData(["comments", "conv_1"], [...comments, other, addressed]);
  });
  expect(screen.queryByText("Feedback on a different PR")).not.toBeInTheDocument();
  expect(screen.queryByText(/Add to chat/)).not.toBeInTheDocument();
  state.diff = { ...state.diff!, head_sha: "c".repeat(40) };
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Summary" }));
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Changes" }));
  expect(screen.queryByText(/Earlier revision/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "More actions for hello.py" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Show earlier comments" }));
  expect(screen.getAllByText(/Earlier revision/).length).toBeGreaterThan(0);
  const card = within(screen.getAllByRole("region", { name: "Local review comment" })[0]!);
  expect(
    card.queryByRole("button", { name: /Attach to agent|Mark addressed|Reopen/ }),
  ).not.toBeInTheDocument();
  await userEvent.click(card.getByRole("button", { name: "Edit local comment" }));
  await userEvent.clear(card.getByRole("textbox", { name: "Edit local comment" }));
  await userEvent.type(
    card.getByRole("textbox", { name: "Edit local comment" }),
    "Validate empty input",
  );
  const originalAnchor = { ...comments[0]!.anchor_metadata! };
  failMutation = true;
  await userEvent.click(card.getByRole("button", { name: "Save" }));
  expect(await card.findByRole("alert")).toHaveTextContent("Try again");
  expect(card.getByRole("textbox", { name: "Edit local comment" })).toHaveValue(
    "Validate empty input",
  );
  expect(contexts.result.current[0]).toMatchObject({
    body: "Handle empty input",
    anchor_metadata: originalAnchor,
  });
  failMutation = false;
  await userEvent.click(card.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(comments[0]?.body).toBe("Validate empty input"));
  expect(contexts.result.current[0]?.body).toBe("Validate empty input");
  expect(contexts.result.current[0]?.anchor_metadata).toEqual(originalAnchor);
  failMutation = true;
  await userEvent.click(card.getByRole("button", { name: "Delete local comment" }));
  expect(await card.findByRole("alert")).toHaveTextContent("Try again");
  expect(contexts.result.current[0]).toMatchObject({
    body: "Validate empty input",
    anchor_metadata: originalAnchor,
  });
  failMutation = false;
  await userEvent.click(card.getByRole("button", { name: "Delete local comment" }));
  await waitFor(() =>
    expect(screen.queryByRole("region", { name: "Local review comment" })).not.toBeInTheDocument(),
  );
  expect(contexts.result.current).toHaveLength(0);
});

describe("a host that shows each pull request in a place of its own", () => {
  function listPrs(prs: PullRequestAssociation[]) {
    state.storesPrs = false;
    Object.assign(state.info!.data!, {
      tracking_available: true,
      selected_pr_url: prs[0]!.url,
      prs,
    });
  }
  const FIRST: PullRequestAssociation = {
    ...OTHER_PR,
    url: "https://github.com/acme/app/pull/6000",
    number: 6000,
  };

  it("hands a chosen pull request to the host and keeps showing the list", async () => {
    const user = userEvent.setup();
    listPrs([FIRST, OTHER_PR]);
    const onOpenPullRequest = vi.fn();
    renderPanel(false, true, onOpenPullRequest);
    const list = screen.getByRole("list", { name: "Pull requests" });
    await user.click(within(list).getByRole("button", { name: "acme/app #6001" }));
    expect(onOpenPullRequest).toHaveBeenCalledWith(OTHER_PR.url);
    expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
  });

  it("lists a session's only pull request rather than opening it in the list's place", async () => {
    const user = userEvent.setup();
    listPrs([FIRST]);
    const onOpenPullRequest = vi.fn();
    renderPanel(false, true, onOpenPullRequest);
    const list = screen.getByRole("list", { name: "Pull requests" });
    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    await user.click(within(list).getByRole("button", { name: "acme/app #6000" }));
    expect(onOpenPullRequest).toHaveBeenCalledWith(FIRST.url);
  });
  it.each([
    {
      shape: "an older host that sends only the branch's pull request",
      setUp: () => {
        state.storesPrs = false;
      },
    },
    {
      shape: "a host whose list of linked pull requests isn't synced yet",
      setUp: () => {
        state.storesPrs = true;
        state.stored.conv_1 = [];
        state.unsynced.add("conv_1");
        Object.assign(state.info!.data!, { tracking_available: true });
      },
    },
  ])("lists the branch's pull request from $shape, and hands it over too", async ({ setUp }) => {
    const user = userEvent.setup();
    setUp();
    const url = state.info!.data!.pr!.url;
    const onOpenPullRequest = vi.fn();
    renderPanel(false, true, onOpenPullRequest);
    expect(screen.queryByRole("tab", { name: "Summary" })).toBeNull();
    const list = screen.getByRole("list", { name: "Pull requests" });
    await user.click(
      within(list).getByRole("button", { name: /^example\.com\/acme\/app #6000 \(from branch\)/ }),
    );
    expect(onOpenPullRequest).toHaveBeenCalledWith(url);
  });

  it("titles an older host's list and keeps its Refresh", () => {
    state.storesPrs = false;
    renderPanel(false, true, vi.fn());
    expect(screen.getByRole("list", { name: "Pull requests" })).toBeVisible();
    expect(screen.getByRole("heading", { name: "Pull Requests" })).toBeVisible();
    expect(screen.getByRole("button", { name: /Refresh/ })).toBeVisible();
  });

  it("still shows the branch's pull request itself without a host to hand it to", () => {
    state.storesPrs = false;
    renderPanel(false, true);
    expect(screen.getByRole("tab", { name: "Summary" })).toBeVisible();
    expect(screen.queryByRole("list", { name: "Pull requests" })).toBeNull();
  });
});
