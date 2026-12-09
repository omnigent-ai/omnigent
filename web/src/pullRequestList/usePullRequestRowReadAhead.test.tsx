// A list row's Changes read ahead through the session's host, with the real query options, read
// queue and page hooks: the page opening the row finds what was read ahead, without asking again.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => true,
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: (selector: unknown) =>
    typeof selector === "function"
      ? (selector as (state: { conversationId: null; sessionStatus: "idle" }) => unknown)({
          conversationId: null,
          sessionStatus: "idle",
        })
      : undefined,
}));
const v2 = vi.hoisted(() => ({ on: true }));
vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => v2.on }));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

import {
  pullRequestPatchRevision,
  usePullRequestChangedFiles,
  usePullRequestDiff,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { resetStackWarmupQueues } from "@/pullRequestPage/usePullRequestStackWarmup";
import type { PullRequestListEntry } from "@/shell/PullRequestListRows";

import {
  ROW_READ_AHEAD_PER_MINUTE,
  resetRowReadAheadForTests,
  type RowReadAhead,
  takeRowReadAhead,
} from "./rowReadAhead";
import { rowReadsAhead, usePullRequestRowReadAhead } from "./usePullRequestRowReadAhead";

const OPEN = "https://github.com/acme/app/pull/1";
const MERGED = "https://github.com/acme/app/pull/2";
const OTHER = "https://github.com/acme/app/pull/3";
const HEAD = "a".repeat(40);
const BASE = "b".repeat(40);

function entry(url: string, over: Partial<PullRequestListEntry> = {}): PullRequestListEntry {
  return {
    association: { url, host: "github.com", repository: "acme/app", number: 1 },
    pr: { url, state: url === MERGED ? "MERGED" : "OPEN", head_sha: HEAD, base_sha: BASE },
    offline: false,
    status: "ready",
    ...over,
  } as PullRequestListEntry;
}

/** Requests the host was asked, as `files:<pr>` and `patch:<pr>`. */
let askedFor: string[] = [];

/**
 * The session's host: each request it was asked, by its resource. `hold` keeps a request
 * unanswered until the promise it returns settles.
 */
function stubHost(hold?: (kind: "files" | "patch", prUrl: string) => Promise<void> | undefined) {
  const asked: string[] = [];
  askedFor = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname;
      const prUrl = url.searchParams.get("pr_url") ?? "";
      if (path.endsWith("/resources/github/changes")) {
        asked.push("files");
        askedFor.push(`files:${prUrl}`);
        await hold?.("files", prUrl);
        return new Response(
          JSON.stringify({
            available: true,
            data: [{ path: "src/app.ts", status: "modified", additions: 1, deletions: 0 }],
          }),
        );
      }
      if (path.endsWith("/resources/github/diff")) {
        asked.push("patch");
        askedFor.push(`patch:${prUrl}`);
        await hold?.("patch", prUrl);
        return new Response(
          JSON.stringify({ object: "session.github.pr_diff", patch: "diff --git a/x b/x\n" }),
        );
      }
      asked.push(path);
      return new Response("{}");
    }),
  );
  return asked;
}

let readAhead: RowReadAhead | null = null;
const OWN_EVERY_ROW = () => true;

/** Each list's read-ahead by name, for tests with two lists in one window. */
const lists: Record<string, RowReadAhead | null> = {};

function ListRows({
  entries,
  ownRow = OWN_EVERY_ROW,
  hostAvailable = true,
  name,
}: {
  entries: PullRequestListEntry[];
  ownRow?: (url: string) => boolean;
  hostAvailable?: boolean;
  name?: string;
}) {
  readAhead = usePullRequestRowReadAhead({
    conversationId: "conv_1",
    entryFor: (url) => entries.find((each) => each.association.url === url),
    ownRow,
    hostAvailable,
  });
  if (name) lists[name] = readAhead;
  return null;
}

/** The PR's page, reading its Changes as the panel does. */
function PageChanges({ seen }: { seen: { files?: unknown; patch?: unknown } }) {
  const revision = pullRequestPatchRevision({ head_sha: HEAD, base_sha: BASE });
  seen.files = usePullRequestChangedFiles("conv_1", true, OPEN, revision).data;
  seen.patch = usePullRequestDiff("conv_1", true, OPEN, revision).data;
  return null;
}

/** Wait for the queue's idle slices and gaps, in real time. */
const settle = (ms = 1_500) =>
  act(
    () =>
      new Promise<void>((resolve) => {
        setTimeout(resolve, ms);
      }),
  );

describe("usePullRequestRowReadAhead", () => {
  let client: QueryClient;
  let lines: string[];
  beforeEach(() => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    resetRowReadAheadForTests();
    resetStackWarmupQueues();
    lines = [];
    vi.spyOn(console, "info").mockImplementation((line: string) => {
      if (line.includes("row read ahead")) lines.push(line);
    });
  });
  afterEach(() => {
    cleanup();
    client.clear();
    readAhead = null;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  const renderList = (props: Parameters<typeof ListRows>[0]) =>
    render(
      <QueryClientProvider client={client}>
        <ListRows {...props} />
      </QueryClientProvider>,
    );

  it("reads a rested row's files and patch, which its page then finds without asking again", async () => {
    const asked = stubHost();
    renderList({ entries: [entry(OPEN)] });
    act(() => readAhead!.pointerEnter(OPEN));
    await settle();
    expect(asked.toSorted()).toEqual(["files", "patch"]);
    expect(lines).toEqual([
      "[omnigent] pull request row read ahead trigger=pointer outcome=started reads=2",
    ]);

    const seen: { files?: unknown; patch?: unknown } = {};
    render(
      <QueryClientProvider client={client}>
        <PageChanges seen={seen} />
      </QueryClientProvider>,
    );
    await settle(100);
    expect(seen.files).toBeDefined();
    expect(seen.patch).toBeDefined();
    expect(asked).toHaveLength(2);
  });

  it("names the keyboard when the active row rests, and reads nothing it already has", async () => {
    const asked = stubHost();
    renderList({ entries: [entry(OPEN)] });
    act(() => readAhead!.focus(OPEN));
    await settle();
    act(() => readAhead!.focus(null));
    act(() => readAhead!.pointerEnter(OPEN));
    await settle();
    expect(asked).toHaveLength(2);
    expect(lines).toEqual([
      "[omnigent] pull request row read ahead trigger=keyboard outcome=started reads=2",
    ]);
  });

  it("waits through a rest on a row still reading its PR, and reads ahead once it answers", async () => {
    const asked = stubHost();
    const loading = entry(OPEN, { status: "loading", pr: undefined });
    const view = renderList({ entries: [loading] });
    act(() => readAhead!.pointerEnter(OPEN));
    await settle(300);
    expect(asked).toEqual([]);
    view.rerender(
      <QueryClientProvider client={client}>
        <ListRows entries={[entry(OPEN)]} />
      </QueryClientProvider>,
    );
    await settle();
    expect(asked.toSorted()).toEqual(["files", "patch"]);
    expect(lines).toEqual([
      "[omnigent] pull request row read ahead trigger=pointer outcome=started reads=2",
    ]);
  });

  it("reads nothing for a merged row, a sub-agent's row, or a sweep across rows", async () => {
    const asked = stubHost();
    renderList({ entries: [entry(OPEN), entry(MERGED)], ownRow: (url) => url !== OPEN });
    act(() => readAhead!.pointerEnter(MERGED));
    await settle(300);
    act(() => readAhead!.pointerEnter(OPEN));
    await settle(300);
    expect(asked).toEqual([]);
    expect(lines).toEqual([]);
  });

  it("reads one row ahead in the window, and lets a row another list took it from read again", async () => {
    let answerFiles: () => void = () => {};
    const filesHeld = new Promise<void>((resolve) => {
      answerFiles = resolve;
    });
    stubHost((kind, prUrl) => (kind === "files" && prUrl === OPEN ? filesHeld : undefined));
    render(
      <QueryClientProvider client={client}>
        <ListRows name="a" entries={[entry(OPEN)]} />
        <ListRows name="b" entries={[entry(OTHER)]} />
      </QueryClientProvider>,
    );
    act(() => lists.a!.focus(OPEN));
    await vi.waitFor(() => expect(askedFor).toContain(`files:${OPEN}`));
    // The other list's row rests while the first row's files are still out.
    act(() => lists.b!.pointerEnter(OTHER));
    await settle();
    answerFiles();
    await settle();
    expect(askedFor).toContain(`files:${OTHER}`);
    expect(askedFor).not.toContain(`patch:${OPEN}`);
    // Back on the first row: it reads the patch the other list's rest cancelled.
    act(() => lists.a!.pointerEnter(OPEN));
    await settle();
    expect(askedFor).toContain(`patch:${OPEN}`);
    expect(lines.at(-1)).toBe(
      "[omnigent] pull request row read ahead trigger=pointer outcome=started reads=1",
    );
  });

  it("keeps a newer rest in another list when an older one's row finishes reading its PR", async () => {
    let answerFiles: () => void = () => {};
    const filesHeld = new Promise<void>((resolve) => {
      answerFiles = resolve;
    });
    stubHost((kind, prUrl) => (kind === "files" && prUrl === OTHER ? filesHeld : undefined));
    const loading = entry(OPEN, { status: "loading", pr: undefined });
    const lists2 = (first: PullRequestListEntry) => (
      <QueryClientProvider client={client}>
        <ListRows name="a" entries={[first]} />
        <ListRows name="b" entries={[entry(OTHER)]} />
      </QueryClientProvider>
    );
    const view = render(lists2(loading));
    // The keyboard rests on a row still reading its PR, then the pointer on another list's row.
    act(() => lists.a!.focus(OPEN));
    await settle(300);
    act(() => lists.b!.pointerEnter(OTHER));
    await vi.waitFor(() => expect(askedFor).toEqual([`files:${OTHER}`]));
    // The first row's PR answers while the keyboard still rests on it.
    view.rerender(lists2(entry(OPEN)));
    answerFiles();
    await settle();
    expect(askedFor).toEqual([`files:${OTHER}`, `patch:${OTHER}`]);
  });

  it("counts the window's allowance across lists, and says when it's used", async () => {
    const asked = stubHost();
    for (let index = 0; index < ROW_READ_AHEAD_PER_MINUTE - 1; index += 1) {
      takeRowReadAhead(Date.now());
    }
    render(
      <QueryClientProvider client={client}>
        <ListRows name="a" entries={[entry(OPEN)]} />
        <ListRows name="b" entries={[entry(OTHER)]} />
      </QueryClientProvider>,
    );
    act(() => lists.a!.pointerEnter(OPEN));
    await settle(300);
    act(() => lists.b!.pointerEnter(OTHER));
    await settle();
    expect(lines).toEqual([
      "[omnigent] pull request row read ahead trigger=pointer outcome=started reads=2",
      "[omnigent] pull request row read ahead trigger=pointer outcome=capped reads=0",
    ]);
    expect(asked.toSorted()).toEqual(["files", "patch"]);
  });

  it("offers no read-ahead while the session's host can't answer", () => {
    stubHost();
    renderList({ entries: [entry(OPEN)], hostAvailable: false });
    expect(readAhead).toBeNull();
  });

  it("offers no read-ahead without Pull Requests v2", () => {
    v2.on = false;
    try {
      stubHost();
      renderList({ entries: [entry(OPEN)] });
      expect(readAhead).toBeNull();
    } finally {
      v2.on = true;
    }
  });

  it("holds the host's reads ahead after one fails, and keeps the allowance while held", async () => {
    const asked: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        const prUrl = url.searchParams.get("pr_url") ?? "";
        asked.push(`${url.pathname.split("/").at(-1)}:${prUrl}`);
        // The host refuses the first row's reads, as it does once GitHub limits it.
        if (prUrl === OPEN) return new Response("rate limited", { status: 502 });
        return new Response(JSON.stringify({ available: true, data: [] }));
      }),
    );
    renderList({ entries: [entry(OPEN), entry(OTHER)] });
    act(() => readAhead!.pointerEnter(OPEN));
    await settle();
    expect(asked.some((request) => request.endsWith(`:${OPEN}`))).toBe(true);
    act(() => readAhead!.pointerLeave(OPEN));
    act(() => readAhead!.pointerEnter(OTHER));
    await settle();
    // Held: nothing goes to the host, and the rest takes none of the window's allowance.
    expect(lines.at(-1)).toBe(
      "[omnigent] pull request row read ahead trigger=pointer outcome=held reads=0",
    );
    expect(asked.filter((request) => request.endsWith(`:${OTHER}`))).toEqual([]);
    for (let index = 0; index < ROW_READ_AHEAD_PER_MINUTE - 1; index += 1) {
      expect(takeRowReadAhead(Date.now())).toBe(true);
    }
  });

  it.each(["unlinked", "pushed"] as const)(
    "drops a row's unsent reads once it's %s since its rest began",
    async (change) => {
      let answerFiles: () => void = () => {};
      const filesHeld = new Promise<void>((resolve) => {
        answerFiles = resolve;
      });
      stubHost((kind) => (kind === "files" ? filesHeld : undefined));
      const view = renderList({ entries: [entry(OPEN)] });
      act(() => readAhead!.pointerEnter(OPEN));
      await vi.waitFor(() => expect(askedFor).toEqual([`files:${OPEN}`]));
      // While the files are out and the patch waits its turn, the session unlinks the row or
      // its head moves.
      const pushed = entry(OPEN, {
        pr: { url: OPEN, state: "OPEN", head_sha: "c".repeat(40), base_sha: BASE },
      } as Partial<PullRequestListEntry>);
      view.rerender(
        <QueryClientProvider client={client}>
          {change === "unlinked" ? (
            <ListRows entries={[entry(OPEN)]} ownRow={() => false} />
          ) : (
            <ListRows entries={[pushed]} />
          )}
        </QueryClientProvider>,
      );
      answerFiles();
      await settle();
      expect(askedFor).toEqual([`files:${OPEN}`]);
    },
  );
});

describe("rowReadsAhead", () => {
  it("takes only an open GitHub PR whose own read gave its head and base", () => {
    expect(rowReadsAhead(entry(OPEN))).toBe(true);
    expect(rowReadsAhead(entry(MERGED))).toBe(false);
    expect(rowReadsAhead(entry(OPEN, { offline: true }))).toBe(false);
    expect(rowReadsAhead(entry(OPEN, { status: "loading", pr: undefined }))).toBe("not_ready");
    expect(rowReadsAhead(entry(OPEN, { status: "error" }))).toBe(false);
    expect(rowReadsAhead(entry(OPEN, { pr: undefined }))).toBe(false);
    expect(
      rowReadsAhead(
        entry(OPEN, {
          association: {
            url: OPEN,
            host: "dev.azure.com",
            repository: "acme/app",
            number: 1,
            provider: "azure_devops",
          } as PullRequestListEntry["association"],
        }),
      ),
    ).toBe(false);
    expect(
      rowReadsAhead(
        entry(OPEN, { pr: { url: OPEN, state: "OPEN" } as PullRequestListEntry["pr"] }),
      ),
    ).toBe(false);
    expect(rowReadsAhead(undefined)).toBe(false);
  });
});
