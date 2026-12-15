// The Subagents rail's request count for a large tree: one tree read per staleness interval,
// with each row reading the list that read wrote, and per-list polls only as a fallback.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as UseAgentCostsModule from "@/hooks/useAgentCosts";
import { useSession } from "@/hooks/useSession";
import { setOmnigentHostConfig } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { SubagentsPanel } from "./SubagentsPanel";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));
vi.mock("@/hooks/useAgentCosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentCostsModule>()),
  useAgentCosts: () => ({ data: undefined }),
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: vi.fn(),
}));
// As in SubagentsPanel.test.tsx: plain SVGs so jsdom doesn't resolve @lobehub/ui's tooltips.
vi.mock("@/components/icons/ClaudeIcon", () => ({ ClaudeIcon: () => <svg /> }));
vi.mock("@/components/icons/CodexIcon", () => ({ CodexIcon: () => <svg /> }));
vi.mock("@/components/icons/OpenCodeIcon", () => ({ OpenCodeIcon: () => <svg /> }));
vi.mock("@/components/icons/KiroIcon", () => ({ KiroIcon: () => <svg /> }));
vi.mock("@/components/icons/PiIcon", () => ({ PiIcon: () => <svg /> }));

const POLL_MS = 30_000;
const ROOT = "conv_root";
const CHILDREN = 40;
/** Every child has one sub-agent, and the first child's sub-agent has one more. */
const childId = (i: number) => `conv_c${i}`;
const grandchildId = (i: number) => `conv_g${i}`;
const GREAT_GRANDCHILD = "conv_gg0";

const wire = (id: string, extra: object = {}) => ({ id, title: null, busy: false, ...extra });

/** The tree's one-level listing for one parent, as the server answers it. */
function directChildren(parentId: string): object[] {
  if (parentId === ROOT) return Array.from({ length: CHILDREN }, (_, i) => wire(childId(i)));
  const child = /^conv_c(\d+)$/.exec(parentId);
  if (child) return [wire(grandchildId(Number(child[1])))];
  if (parentId === grandchildId(0)) return [wire(GREAT_GRANDCHILD)];
  return [];
}

/** The tree breadth-first with depths, as `?descendants=true` answers it. */
function descendantRows(): object[] {
  const level1 = directChildren(ROOT).map((row) => ({ ...row, depth: 1 }));
  const level2 = Array.from({ length: CHILDREN }, (_, i) =>
    wire(grandchildId(i), { depth: 2, parent_session_id: childId(i) }),
  );
  const level3 = [wire(GREAT_GRANDCHILD, { depth: 3, parent_session_id: grandchildId(0) })];
  return [...level1, ...level2, ...level3];
}

interface Requests {
  tree: number;
  lists: Map<string, number>;
}

function serveTree({ treeStatus = 200 }: { treeStatus?: number } = {}): Requests {
  const requests: Requests = { tree: 0, lists: new Map() };
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "http://test.local");
    const match = /^\/v1\/sessions\/([^/]+)\/child_sessions$/.exec(url.pathname);
    if (!match) return new Response("{}", { status: 404 });
    const parentId = decodeURIComponent(match[1]!);
    if (url.searchParams.get("descendants") === "true") {
      requests.tree += 1;
      if (treeStatus !== 200) return new Response("{}", { status: treeStatus });
      return new Response(JSON.stringify({ object: "list", data: descendantRows() }));
    }
    requests.lists.set(parentId, (requests.lists.get(parentId) ?? 0) + 1);
    return new Response(JSON.stringify({ object: "list", data: directChildren(parentId) }));
  });
  return requests;
}

const listRequests = (requests: Requests) =>
  [...requests.lists.values()].reduce((sum, count) => sum + count, 0);

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SubagentsPanel conversationId={ROOT} rootSessionId={ROOT} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** Lets fetches resolve and React commit, without moving the poll clock. */
async function settle() {
  for (let i = 0; i < 5; i++) {
    // Each flush allows React to schedule the next batch of work.
    // oxlint-disable-next-line no-await-in-loop
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
  }
}

const renderedRows = () =>
  screen.getAllByTestId("subagent-row").map((row) => row.getAttribute("data-child-session-id"));

beforeEach(() => {
  setOmnigentHostConfig({ pollIntervals: { childSessions: POLL_MS / 1000 } });
  vi.useFakeTimers({ shouldAdvanceTime: false });
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(useSession).mockReturnValue({
    session: null,
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useSession>);
});

afterEach(() => {
  cleanup();
  setOmnigentHostConfig({});
  vi.useRealTimers();
});

describe("SubagentsPanel tree read", () => {
  it("does not poll when the host leaves the interval unset", async () => {
    setOmnigentHostConfig({});
    const requests = serveTree();
    renderPanel();
    await settle();

    expect(renderedRows()).toHaveLength(CHILDREN * 2 + 1);
    const before = listRequests(requests);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_MS * 3);
    });
    await settle();
    expect(requests.tree).toBe(1);
    expect(listRequests(requests)).toBe(before);
  });

  it("renders the whole tree from one read and polls only that read", async () => {
    const requests = serveTree();
    renderPanel();
    await settle();

    // Every level comes from the tree read: no row asked for its own list.
    expect(renderedRows()).toHaveLength(CHILDREN * 2 + 1);
    expect(renderedRows()).toContain(GREAT_GRANDCHILD);
    expect(requests.tree).toBe(1);
    // Only the root list is read directly, on mount, before the tree read answers.
    expect([...requests.lists.keys()]).toEqual([ROOT]);
    const listsAfterOpen = listRequests(requests);

    for (let interval = 1; interval <= 3; interval++) {
      // Each interval must settle before advancing the next one.
      // oxlint-disable-next-line no-await-in-loop
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_MS);
      });
      // oxlint-disable-next-line no-await-in-loop
      await settle();
    }
    // One tree read per interval, and no per-list polls at all.
    expect(requests.tree).toBe(4);
    expect(listRequests(requests)).toBe(listsAfterOpen);
  });

  it("falls back to each list's own read and poll when the tree read fails", async () => {
    const requests = serveTree({ treeStatus: 500 });
    renderPanel();
    await settle();

    expect(renderedRows()).toContain(GREAT_GRANDCHILD);
    // Root, each child and each grandchild above the depth cap read their own list.
    const polledLists = 1 + CHILDREN + CHILDREN;
    expect(requests.lists.size).toBe(polledLists);

    const before = listRequests(requests);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_MS);
    });
    await settle();
    expect(listRequests(requests) - before).toBe(polledLists);
  });
});
